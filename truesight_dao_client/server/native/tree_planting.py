#!/usr/bin/env python3
"""[TREE PLANTING EVENT] handled natively in Edgar (KAN-284 / W4 -- SunMint tab).

Python port of ``processTreePlantingTelegramLogs`` in tokenomics
``google_app_scripts/1Jp8qNIBCZaRTlmOmbJoJmYnSFyXtQkUHP2Qv5uqKZpt0Ugo-e25nhASF/
process_tree_planting_telegram_logs.js``.

DEDUPE MARKER -- what :func:`claim` claims. The Apps Script cron keeps NO
separate tracking tab: the ``SunMint Tree Planting`` tab IS its dedupe surface,
read by three belts, all of which must miss for the cron to append a row:

  * ``getProcessedRequestTxIds_`` -- col V ``request_transaction_id``
    (header-located), the AUTHORITATIVE key (DEDUP_KEY_CONVENTION.md: the signed
    Request Transaction ID, never a transport id);
  * ``getProcessedMessageIds`` -- col D ``Telegram Message ID``;
  * ``getProcessedFileIds`` -- col H ``Telegram File IDs``.

So :func:`claim` appends a stub row to that tab (update id, message id, marker
status, and the signed Request Transaction ID at the header-located col) BEFORE
the Telegram Chat Logs intake row exists, so the cron's txid belt skips it.
:func:`handle` completes the same row; :func:`release` blanks the marker cells so
the cron picks the event up instead.

Scope: the SunMint tab ONLY. The second GAS target for this event,
``processCfrProgramSubmissionsFromTelegramChatLogs`` (the governor-only
``cfr program`` mirror), is a separate flow and a separate PR.
"""

from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass, field

from ..sheets import base as sheets
from .base import FlowSpec, IntakeMeta, NativeContext, register

logger = logging.getLogger("dao_protocol.native.tree_planting")

FLOW = "tree_planting"
EVENT_TAG = "[TREE PLANTING EVENT]"
GAS_ACTION = "processTreePlantingTelegramLogs"

OPS_SHEET_ID = "1qbZZhf-_7xzmDTriaJVWj6OZshyQsFkdsAV8-pyzASQ"
CHAT_LOGS_TAB = "Telegram Chat Logs"
SUNMINT_TAB = "SunMint Tree Planting"

TX_HEADER = "request_transaction_id"
SIGNATURE_HEADER = "my digital signature"
PROCESSED_BY_HEADER = "Processed By"

# SunMint Tree Planting, 0-based (identical to the Apps Script row layout).
UPDATE_ID_COL = 0
MESSAGE_ID_COL = 3
FILE_ID_COL = 7
STATUS_COL = 12

# The Apps Script writes 20 literal cells (A..T) then appends
# ``sunmintTxAndSigColumnTail_`` for the header-located tx/sig columns.
BASE_ROW_WIDTH = 20
TAIL_FIRST_COL = 20

STATUS_NEW = "NEW"
STATUS_INVALID = "INVALID"

PROCESSED_BY = "Edgar native (KAN-284)"
CLAIMED_STATUS = "Edgar native (KAN-284) - claimed"
RELEASED_STATUS = "Edgar native (KAN-284) - released to Apps Script"

_PHOTO_FILENAME = re.compile(r"- Photo URL: .+/([^/]+\.(?:jpg|jpeg|png|gif))$", re.MULTILINE)
_TX_ID = re.compile(r"Request Transaction ID:\s*([^\n]+)", re.IGNORECASE)
_SIGNATURE = re.compile(r"My Digital Signature:\s*([^\n]+)", re.IGNORECASE)


@dataclass(frozen=True)
class TreePlanting:
    """The fields of one [TREE PLANTING EVENT] submission."""

    latitude: str = "N/A"
    longitude: str = "N/A"
    species: str = "Unknown"
    cost: str = "N/A"
    planting_time: str = "N/A"
    plot_id: str = ""
    photo_url: str = ""
    photo_filename: str = ""
    submission_source: str = ""
    handle: str = ""
    submitted_name: str = ""
    request_transaction_id: str = ""
    signature: str = ""


@dataclass(frozen=True)
class ChatContext:
    """The Telegram Chat Logs cells the Apps Script copies off the intake row."""

    chatroom_id: str = ""
    chatroom_name: str = ""
    status_date: str = ""


@dataclass
class Plan:
    """What the handler would write (or did)."""

    row: list[str] = field(default_factory=list)
    status: str = ""
    outcome: str = ""
    dedupe_hit: str = ""


# --- parsing ----------------------------------------------------------------


def _q(tab: str) -> str:
    return sheets.quoted_prefix(tab)


def _col_letter(idx0: int) -> str:
    letters = ""
    n = idx0 + 1
    while n:
        n, rem = divmod(n - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def _at(row: list, idx: int) -> str:
    return str(row[idx] or "") if idx < len(row) else ""


def _header_index(headers: list[str], name: str) -> int:
    want = name.strip().lower()
    for i, h in enumerate(headers):
        if str(h or "").strip().lower() == want:
            return i
    return -1


def _field(text: str, label: str) -> str:
    m = re.search(rf"^- {re.escape(label)}: (.+)$", text or "", re.MULTILINE)
    return m.group(1).strip() if m else ""


def _coord(text: str, label: str) -> str:
    """A coordinate cell, or 'N/A' when absent / unparseable / not finite."""
    raw = _field(text, label)
    if not raw:
        return "N/A"
    try:
        value = float(raw)
    except ValueError:
        return "N/A"
    return raw if math.isfinite(value) else "N/A"


def extract_filename_from_photo_url(text: str) -> str:
    m = _PHOTO_FILENAME.search(text or "")
    return m.group(1) if m else ""


def parse(text: str) -> TreePlanting:
    """Parse one [TREE PLANTING EVENT] payload (same extractors as the Apps Script)."""
    body = text or ""
    tx = _TX_ID.search(body)
    sig = _SIGNATURE.search(body)
    return TreePlanting(
        latitude=_coord(body, "Latitude"),
        longitude=_coord(body, "Longitude"),
        species=_field(body, "Species") or "Unknown",
        cost=_field(body, "Cost") or "N/A",
        planting_time=_field(body, "Planting Time") or "N/A",
        plot_id=_field(body, "Plot ID"),
        photo_url=_field(body, "Photo URL"),
        photo_filename=extract_filename_from_photo_url(body),
        submission_source=_field(body, "Submission Source"),
        handle=_field(body, "Handle"),
        submitted_name=_field(body, "Submitted Name"),
        request_transaction_id=tx.group(1).strip() if tx else "",
        signature=sig.group(1).strip() if sig else "",
    )


def _file_key(p: TreePlanting) -> str:
    """The Telegram file id (col H) -- the photo filename without its extension."""
    return p.photo_filename.rsplit(".", 1)[0] if p.photo_filename else ""


def has_evidence(p: TreePlanting) -> bool:
    """The Apps Script evidence gate: coordinates AND a photo, else INVALID."""
    return p.latitude != "N/A" and p.longitude != "N/A" and bool(p.photo_url)


# --- row assembly -----------------------------------------------------------


def tx_and_sig_tail(tx_col: int, request_tx_id: str, sig_col: int, sig_val: str) -> list[str]:
    """Port of ``sunmintTxAndSigColumnTail_``: pad to the header-located tx/sig cols."""
    n = max(0, tx_col - 19, sig_col - 19)
    tail = [""] * n
    if TAIL_FIRST_COL <= tx_col < TAIL_FIRST_COL + n:
        tail[tx_col - 20] = request_tx_id or ""
    if TAIL_FIRST_COL <= sig_col < TAIL_FIRST_COL + n:
        tail[sig_col - 20] = sig_val or ""
    return tail


def _build_row(
    meta: IntakeMeta,
    text: str,
    planting: TreePlanting,
    chat: ChatContext,
    status: str,
    tx_col: int,
    sig_col: int,
) -> list[str]:
    row = [""] * BASE_ROW_WIDTH
    row[0] = meta.update_id
    row[1] = chat.chatroom_id
    row[2] = chat.chatroom_name
    row[3] = meta.message_id
    row[4] = planting.handle
    row[5] = text or ""
    row[6] = chat.status_date
    row[7] = _file_key(planting)
    row[8] = planting.photo_url
    row[9] = planting.submitted_name
    row[10] = planting.latitude
    row[11] = planting.longitude
    row[12] = status
    row[13] = planting.species
    row[14] = ""  # GitHub Commit URL -- the image upload is a separate step
    row[15] = planting.cost
    row[16] = planting.planting_time
    row[19] = planting.plot_id
    return row + tx_and_sig_tail(
        tx_col, planting.request_transaction_id, sig_col, planting.signature
    )


# --- sheet reads ------------------------------------------------------------


def _header_and_rows() -> tuple[list[str], list[list]]:
    values = sheets.get_values(OPS_SHEET_ID, f"{_q(SUNMINT_TAB)}!A1:Z") or []
    if not values:
        return [], []
    return [str(h or "").strip() for h in values[0]], values[1:]


def _find_row(update_id: str) -> int | None:
    """1-based SunMint row whose col A is ``update_id`` (newest first), or None."""
    if not update_id:
        return None
    rows = sheets.get_values(OPS_SHEET_ID, f"{_q(SUNMINT_TAB)}!A2:A") or []
    for offset in range(len(rows) - 1, -1, -1):
        if rows[offset] and str(rows[offset][0]).strip() == update_id:
            return offset + 2
    return None


def _chat_context(message_id: str) -> ChatContext:
    """The intake-row cells copied into the tree row (chatroom id/name, status date)."""
    if not message_id:
        return ChatContext()
    values = sheets.get_values(OPS_SHEET_ID, f"{_q(CHAT_LOGS_TAB)}!A1:Z") or []
    if len(values) < 2:
        return ChatContext()
    headers = [str(h or "").strip() for h in values[0]]
    msg_col = _header_index(headers, "Telegram Message ID")
    if msg_col < 0:
        msg_col = MESSAGE_ID_COL
    status_col = _header_index(headers, "Status date")
    for row in reversed(values[1:]):
        if _at(row, msg_col).strip() != message_id:
            continue
        return ChatContext(
            chatroom_id=_at(row, 1),
            chatroom_name=_at(row, 2),
            status_date=_at(row, status_col) if status_col >= 0 else "",
        )
    return ChatContext()


def _seen_belts(
    rows: list[list], tx_col: int, self_update_id: str
) -> tuple[set[str], set[str], set[str]]:
    """The cron's three dedupe belts, ignoring our own claim stub."""
    seen_tx: set[str] = set()
    seen_msg: set[str] = set()
    seen_file: set[str] = set()
    for row in rows:
        if self_update_id and _at(row, UPDATE_ID_COL).strip() == self_update_id:
            continue
        if tx_col >= 0:
            tx = _at(row, tx_col).strip()
            if tx:
                seen_tx.add(tx)
        msg = _at(row, MESSAGE_ID_COL).strip()
        if msg:
            seen_msg.add(msg)
        file_id = _at(row, FILE_ID_COL).strip()
        if file_id and file_id != "N/A":
            seen_file.add(file_id)
    return seen_tx, seen_msg, seen_file


# --- planning ---------------------------------------------------------------


def build_plan(
    meta: IntakeMeta,
    text: str,
    headers: list[str],
    rows: list[list],
    chat: ChatContext,
) -> Plan:
    """Compute the row and decide whether the cron's dedupe belts already have it."""
    planting = parse(text)
    tx_col = _header_index(headers, TX_HEADER)
    sig_col = _header_index(headers, SIGNATURE_HEADER)
    seen_tx, seen_msg, seen_file = _seen_belts(rows, tx_col, meta.update_id)
    plan = Plan()
    file_key = _file_key(planting)
    if planting.request_transaction_id and planting.request_transaction_id in seen_tx:
        plan.dedupe_hit = "txid"
    elif meta.message_id and meta.message_id in seen_msg:
        plan.dedupe_hit = "message_id"
    elif file_key and file_key in seen_file:
        plan.dedupe_hit = "file_id"
    plan.status = STATUS_NEW if has_evidence(planting) else STATUS_INVALID
    plan.row = _build_row(meta, text, planting, chat, plan.status, tx_col, sig_col)
    plan.outcome = f"skipped: duplicate ({plan.dedupe_hit})" if plan.dedupe_hit else "recorded"
    return plan


# --- claim / complete / release ---------------------------------------------


def claim(meta: IntakeMeta) -> None:
    """Append the stub row carrying the cron's own dedupe markers."""
    headers, _rows = _header_and_rows()
    tx_col = _header_index(headers, TX_HEADER)
    planting = parse(meta.text)
    width = max(BASE_ROW_WIDTH, len(headers), tx_col + 1)
    row = [""] * width
    row[UPDATE_ID_COL] = meta.update_id
    row[MESSAGE_ID_COL] = meta.message_id
    row[STATUS_COL] = CLAIMED_STATUS
    if tx_col >= 0 and planting.request_transaction_id:
        row[tx_col] = planting.request_transaction_id
    sheets.append_row_raw(OPS_SHEET_ID, f"{_q(SUNMINT_TAB)}!A:W", row)


def release(meta: IntakeMeta) -> None:
    """Blank the markers so the Apps Script cron processes this submission instead."""
    row = _find_row(meta.update_id)
    if row is None:
        logger.warning("tree_planting: no claim row to release for %s", meta.update_id)
        return
    headers, _rows = _header_and_rows()
    tx_col = _header_index(headers, TX_HEADER)
    data = [
        {"range": f"{_q(SUNMINT_TAB)}!A{row}", "values": [[""]]},
        {"range": f"{_q(SUNMINT_TAB)}!D{row}", "values": [[""]]},
        {"range": f"{_q(SUNMINT_TAB)}!M{row}", "values": [[RELEASED_STATUS]]},
    ]
    if tx_col >= 0:
        data.append(
            {
                "range": f"{_q(SUNMINT_TAB)}!{_col_letter(tx_col)}{row}",
                "values": [[""]],
            }
        )
    sheets.batch_update(OPS_SHEET_ID, data)


def _ensure_col(headers: list[str], name: str) -> int:
    """1-based column for ``name``, writing the header cell when it is absent."""
    idx = _header_index(headers, name)
    if idx >= 0:
        return idx + 1
    col = len(headers) + 1
    sheets.update_cell(OPS_SHEET_ID, f"{_q(SUNMINT_TAB)}!{_col_letter(col - 1)}1", name)
    return col


def handle(ctx: NativeContext) -> Plan:
    """Compute the plan; in ``on`` mode complete the claim row (one batch update)."""
    headers, rows = _header_and_rows()
    meta = ctx.intake or IntakeMeta(text=ctx.text, update_id="", message_id="")
    plan = build_plan(meta, ctx.text, headers, rows, _chat_context(meta.message_id))
    if ctx.dry_run or plan.dedupe_hit:
        return plan
    proc_col = _ensure_col(headers, PROCESSED_BY_HEADER)
    row = _find_row(meta.update_id)
    if row is None:
        raise RuntimeError(f"claim row for {meta.update_id} vanished")
    values = plan.row + [""] * max(0, proc_col - len(plan.row) - 1) + [PROCESSED_BY]
    sheets.batch_update(
        OPS_SHEET_ID,
        [
            {
                "range": f"{_q(SUNMINT_TAB)}!A{row}:{_col_letter(len(values) - 1)}{row}",
                "values": [values],
            }
        ],
    )
    return plan


def dedupe_key(text: str) -> str:
    return parse(text).request_transaction_id or ""


SPEC = register(
    FlowSpec(
        name=FLOW,
        event_tags=(EVENT_TAG,),
        spreadsheet_id=OPS_SHEET_ID,
        handler=handle,
        dedupe_key=dedupe_key,
        claim=claim,
        release=release,
        replaces_actions=(GAS_ACTION,),
    )
)
