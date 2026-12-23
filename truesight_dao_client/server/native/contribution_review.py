#!/usr/bin/env python3
"""[KAN-321] [CONTRIBUTION REVIEW EVENT] native port.

Python port of ``processApprovalRejections`` in tokenomics
``google_app_scripts/1BHAGZd_T1I5mQnqnAFqUJKX2x_N8Uv05n1O2OohRA908Ja8wVwVxaR7K/
telegram_webhook_listener.js`` (project "TDG - Contributions"; line numbers below are
that file), applied to the ONE review the route just recorded instead of a full scan.

Who may review
==============
Only ``/dao/submit_contribution_review`` calls this, after it has verified the signature
and required a governor or Sentinel signer. The generic ``/dao/submit_contribution``
refuses the tag (KAN-321: Apps Script applies any row carrying it, with no authority
check of its own), so every review that reaches the sheets passed that gate.

What Apps Script does for one review (:223-333)
==============================================
1. Fields come from the header above ``--------`` with ``extractField`` (:348). Its
   ``\\s*`` after the colon can cross a newline, so an EMPTY field reads the next line
   -- mirrored exactly (it only matters for a blank Rejection Reason on an Approve,
   which is never written).
2. The Scored Chatlogs row is found by (hash + Contributor Name), else by hash alone
   (first row with that hash) (:251).
3. A row already in a terminal status is left alone; the intake row is still marked.
4. Approve: col A <- Contributor Name and col I <- TRUE when a name was given (I only
   when not already TRUE); col F <- ``Reviewed``; col G <- TDGs Issued or ``0.00``.
   Reject: col F <- ``Rejected``; col O <- Rejection Reason. Each write clears the
   cell's data validation and restores it (``safeSetValue`` :287) -- ``Rejected`` is
   not on the strict col F list. Here that is ONE atomic ``batchUpdate`` per review.
5. Telegram Chat Logs col X <- TRUE and col Y <- the Transaction ID.

Values are typed as Apps Script ``setValue`` leaves them: TDGs Issued a number, col I
and col X booleans, everything else a plain string (never parsed as a formula).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from ..sheets import base as sheets
from .base import managed_ledger_key
from .locks import spreadsheet_lock

logger = logging.getLogger("dao_protocol.native.contribution_review")

FLOW = "contribution_review"
TAG = "[CONTRIBUTION REVIEW EVENT]"

OPS_SHEET_ID = "1qbZZhf-_7xzmDTriaJVWj6OZshyQsFkdsAV8-pyzASQ"
CHAT_LOGS_TAB = "Telegram Chat Logs"
SCORING_SHEET_ID = "1Tbj7H5ur_egQLRugdXUaSIhEYIKp0vvVv2IZ7WTLCUo"
SCORED_TAB = "Scored Chatlogs"

# Scored Chatlogs columns, 0-based.
COL_CONTRIBUTOR = 0  # A
COL_STATUS = 5  # F
COL_TDG_ISSUED = 6  # G
COL_EXISTING = 8  # I
COL_HASH = 10  # K
COL_REJECTION = 14  # O

TERMINAL = ("Reviewed", "Rejected", "Transferred to Main Ledger", "Entry Error", "Ignored")

PROCESSED = "PROCESSED"
TERMINAL_SKIP = "TERMINAL"
NO_MATCH = "NO_MATCH"
INVALID = "INVALID"


def _q(tab: str) -> str:
    return sheets.quoted_prefix(tab)


def _cell(row: list, idx: int) -> object:
    return row[idx] if 0 <= idx < len(row) and row[idx] is not None else ""


def _s(value: object) -> str:
    return str(value if value is not None else "").strip()


# --------------------------------------------------------------------------- parsing


def extract_field(text: str, label: str) -> str:
    """``extractField`` (:348), including its newline-crossing ``\\s*``."""
    header = str(text or "").split("\n--------")[0]
    match = re.search(
        r"^\s*-\s*" + re.escape(label) + r"\s*:\s*(.+)$", header, re.IGNORECASE | re.MULTILINE
    )
    return match.group(1).strip() if match else ""


@dataclass(frozen=True)
class Review:
    action: str
    hash_key: str
    tdg_issued: str
    rejection_reason: str
    transaction_id: str
    contributor: str


def parse(text: str) -> Review:
    return Review(
        action=extract_field(text, "Action"),
        hash_key=extract_field(text, "Scoring Hash Key"),
        tdg_issued=extract_field(text, "TDGs Issued"),
        rejection_reason=extract_field(text, "Rejection Reason"),
        transaction_id=extract_field(text, "Transaction ID"),
        contributor=extract_field(text, "Contributor Name"),
    )


# --------------------------------------------------------------------------- planning


@dataclass
class Plan:
    outcome: str
    row: int | None = None
    writes: dict = field(default_factory=dict)  # 0-based col -> value
    reason: str = ""


def find_row(scored: list, review: Review) -> tuple[int, list] | None:
    """(hash + contributor) wins, else the FIRST row with the hash (:205-261).

    Returns the 0-based index into ``scored`` (sheet row = index + 1) and the row.
    """
    by_pair: dict[tuple[str, str], int] = {}
    by_hash: dict[str, int] = {}
    for i, row in enumerate(scored):
        key = _s(_cell(row, COL_HASH))
        if not key:
            continue
        by_pair[(key, _s(_cell(row, COL_CONTRIBUTOR)))] = i
        by_hash.setdefault(key, i)
    index = by_pair.get((review.hash_key, review.contributor)) if review.contributor else None
    if index is None:
        index = by_hash.get(review.hash_key)
    return None if index is None else (index, scored[index])


_NUMBER = re.compile(r"^[+-]?(\d+(\.\d*)?|\.\d+)$")
_GROUPED = re.compile(r"^[+-]?\d{1,3}(,\d{3})+(\.\d*)?$")


def _number(raw: str) -> object:
    """``setValue('250.00')`` stores the number 250 (and '1,000' 1000); else text."""
    text = raw.strip()
    if _GROUPED.match(text):
        text = text.replace(",", "")
    return float(text) if _NUMBER.match(text) else raw


def plan_for(review: Review, scored: list) -> Plan:
    """What :246-323 would write for this review."""
    if not review.action or not review.hash_key:
        return Plan(INVALID, reason="Missing Action or Scoring Hash Key")
    found = find_row(scored, review)
    if found is None:
        return Plan(
            NO_MATCH, reason=f"No matching Scored Chatlogs row for hash key {review.hash_key}"
        )
    index, row = found
    if _s(_cell(row, COL_STATUS)) in TERMINAL:
        return Plan(TERMINAL_SKIP, row=index + 1, reason=_s(_cell(row, COL_STATUS)))
    action = review.action.upper()
    writes: dict = {}
    if action == "APPROVE":
        if review.contributor:
            writes[COL_CONTRIBUTOR] = review.contributor
            if _s(_cell(row, COL_EXISTING)).upper() != "TRUE":
                writes[COL_EXISTING] = True
        writes[COL_STATUS] = "Reviewed"
        writes[COL_TDG_ISSUED] = _number(review.tdg_issued or "0.00")
    elif action == "REJECT":
        writes[COL_STATUS] = "Rejected"
        writes[COL_REJECTION] = review.rejection_reason or ""
    else:
        return Plan(INVALID, row=index + 1, reason=f'Unknown action "{review.action}"')
    return Plan(PROCESSED, row=index + 1, writes=writes)


# --------------------------------------------------------------------------- writes


def _cell_value(value: object) -> dict:
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, float):
        return {"numberValue": value}
    return {"stringValue": str(value)}


def _tab_id(service, spreadsheet_id: str, tab: str) -> int:
    meta = (
        service.spreadsheets()
        .get(spreadsheetId=spreadsheet_id, fields="sheets.properties(sheetId,title)")
        .execute()
    )
    for sheet in meta.get("sheets", []):
        props = sheet.get("properties", {})
        if props.get("title") == tab:
            return props["sheetId"]
    raise RuntimeError(f"contribution_review: tab {tab!r} not found")


def _row_validations(service, spreadsheet_id: str, tab: str, row: int) -> list:
    """The data-validation rule of each cell A..O of ``row`` (None when a cell has none)."""
    resp = (
        service.spreadsheets()
        .get(
            spreadsheetId=spreadsheet_id,
            ranges=[f"{_q(tab)}!A{row}:O{row}"],
            includeGridData=True,
            fields="sheets(data(rowData(values(dataValidation))))",
        )
        .execute()
    )
    cells: list = []
    for sheet in resp.get("sheets", []):
        for data in sheet.get("data", []):
            for row_data in data.get("rowData", []):
                cells = [v.get("dataValidation") for v in row_data.get("values", [])]
    return cells


def write_scored(row: int, writes: dict, key_path: str | None) -> None:
    """``safeSetValue`` for every cell of the review, as ONE atomic batchUpdate."""
    service = sheets.sheets_service(key_path)
    sheet_id = _tab_id(service, SCORING_SHEET_ID, SCORED_TAB)
    rules = _row_validations(service, SCORING_SHEET_ID, SCORED_TAB, row)
    requests: list = []
    restore: list = []
    for col in sorted(writes):
        grid = {
            "sheetId": sheet_id,
            "startRowIndex": row - 1,
            "endRowIndex": row,
            "startColumnIndex": col,
            "endColumnIndex": col + 1,
        }
        rule = rules[col] if col < len(rules) else None
        if rule:
            requests.append({"setDataValidation": {"range": grid}})
            restore.append({"setDataValidation": {"range": grid, "rule": rule}})
        requests.append(
            {
                "updateCells": {
                    "range": grid,
                    "rows": [{"values": [{"userEnteredValue": _cell_value(writes[col])}]}],
                    "fields": "userEnteredValue",
                }
            }
        )
    service.spreadsheets().batchUpdate(
        spreadsheetId=SCORING_SHEET_ID, body={"requests": requests + restore}
    ).execute()


def _chat_row(message_id: str, key_path: str | None) -> int | None:
    rows = sheets.get_values(OPS_SHEET_ID, f"{_q(CHAT_LOGS_TAB)}!D:D", key_path=key_path) or []
    for i in range(len(rows) - 1, 0, -1):
        if _s(_cell(rows[i], 0)) == message_id:
            return i + 1
    return None


def mark_intake(message_id: str, transaction_id: str, key_path: str | None) -> int:
    """Col X <- TRUE, col Y <- Transaction ID (:276/:327) on the route's intake row."""
    row = _chat_row(message_id, key_path)
    if row is None:
        raise RuntimeError(f"contribution_review: intake row {message_id} not found")
    data = [{"range": f"{_q(CHAT_LOGS_TAB)}!X{row}", "values": [[True]]}]
    if transaction_id:
        data.append({"range": f"{_q(CHAT_LOGS_TAB)}!Y{row}", "values": [[transaction_id]]})
    sheets.batch_update(OPS_SHEET_ID, data, key_path=key_path)
    return row


# --------------------------------------------------------------------------- entry


def _scored_rows(key_path: str | None) -> list:
    return (
        sheets.get_values(
            SCORING_SHEET_ID,
            f"{_q(SCORED_TAB)}!A:O",
            key_path=key_path,
            value_render_option="UNFORMATTED_VALUE",
        )
        or []
    )


def process(text: str, message_id: str, dry_run: bool = False) -> Plan:
    """Apply one recorded review. Raises on a write failure (the caller falls back to GAS).

    ``INVALID`` / ``NO_MATCH`` leave the intake row unmarked, exactly as Apps Script
    does, so its 15-minute cron keeps reporting them.
    """
    key_path = managed_ledger_key()
    review = parse(text)
    with spreadsheet_lock(SCORING_SHEET_ID):
        plan = plan_for(review, _scored_rows(key_path))
        if dry_run or plan.outcome in (INVALID, NO_MATCH):
            logger.info("contribution_review: %s %s", plan.outcome, plan.reason)
            return plan
        if plan.outcome == PROCESSED:
            write_scored(plan.row, plan.writes, key_path)
        mark_intake(message_id, review.transaction_id, key_path)
    logger.info("contribution_review: %s Scored Chatlogs row %s", plan.outcome, plan.row)
    return plan
