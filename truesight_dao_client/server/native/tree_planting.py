#!/usr/bin/env python3
"""[TREE PLANTING EVENT] handled natively in Edgar (KAN-284).

Python port of ``processTreePlantingTelegramLogs`` (tokenomics
``google_app_scripts/1Jp8qNIBCZaRTlmOmbJoJmYnSFyXtQkUHP2Qv5uqKZpt0Ugo-e25nhASF/``).

ONE event, TWO Apps Script targets -- both are performed here:

* ``processTreePlantingTelegramLogs``  -- writes the row to the public
  ``SunMint Tree Planting`` tab (OPS sheet) and books the farmer settlement on
  the Main Ledger's ``offchain transactions`` tab (``reconcileTreePlanting_``).
* ``processCfrProgramSubmissionsFromTelegramChatLogs`` -- additionally mirrors a
  CFR-origin planting into the private ``cfr program`` sheet.

``replaces_actions`` names BOTH, so the Apps Script webhook fires neither once
this flow succeeds in ``on`` mode. Neither target may be dropped: the CFR one is
ADDITIVE, and the SunMint one feeds the public tree index.

Cron coexistence: the claim is a STUB ROW IN ``SunMint Tree Planting`` itself.
That tab is the ONLY surface the Apps Script cron dedupes on, so a marker kept
anywhere else cannot block it -- the stub therefore carries the cron's own two
belts, and nothing else is invented:

  * col D ``Telegram Message ID``     -- ``getProcessedMessageIds``;
  * col V ``request_transaction_id``  -- ``getProcessedRequestTxIds_`` (the
    authoritative belt, header-located).

The stub's col M ``Status`` is a non-``NEW`` marker, so a [TREE PLANTING LINK
EVENT] that races ahead of the handler is rejected instead of being linked to a
half-written tree. :func:`handle` then OVERWRITES that same row with the real
planting -- it never appends a second one. That is what keeps
``tplResolveSunmintRowIndex_`` unambiguous: it FAILS CLOSED when more than one
non-INVALID row shares a txid, so a stub left lying beside a real row would
make the tree permanently unlinkable from its sold QR bag. :func:`release`
blanks the two belt cells, so the Apps Script cron picks the event up instead.

There is deliberately NO separate tracking tab.
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import re

import requests
from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from ..sheets import base as sheets
from .base import FlowSpec, IntakeMeta, NativeContext, register

logger = logging.getLogger("dao_protocol.native.tree_planting")

FLOW = "tree_planting"
EVENT_TAG = "[TREE PLANTING EVENT]"

GAS_ACTION = "processTreePlantingTelegramLogs"
GAS_ACTION_CFR = "processCfrProgramSubmissionsFromTelegramChatLogs"

OPS_SHEET_ID = "1qbZZhf-_7xzmDTriaJVWj6OZshyQsFkdsAV8-pyzASQ"
MAIN_LEDGER_ID = "1GE7PUq-UT6x2rBN-Q2ksogbWpgyuh2SaxJyG_uEK6PU"

CHAT_LOGS_TAB = "Telegram Chat Logs"
SUNMINT_TAB = "SunMint Tree Planting"
CONTRIBUTORS_TAB = "Contributors Digital Signatures"
OFFCHAIN_TAB = "offchain transactions"
ASSET_RECEIPTS_TAB = "Asset Receipts"
CFR_TAB = "tree planting"

# --- CFR program mirror: the SECOND Apps Script target -----------------------
# ``processCfrProgramSubmissionsFromTelegramChatLogs`` mirrors a CFR-origin
# planting into the private, governor-only ``cfr program`` spreadsheet. It is
# ADDITIVE: never a replacement for the SunMint tab above.
CFR_SPREADSHEET_ENV = "DAO_PROTOCOL_CFR_PROGRAM_SPREADSHEET_ID"
# The private CFR sheet is shared with the agroverse-ledger-manager service account,
# not Edgar's default one, so every CFR read and write uses this key when it is set.
CFR_SA_JSON_ENV = "DAO_PROTOCOL_CFR_PROGRAM_SA_JSON"
CFR_STATUS_RECORDED = "RECORDED"
CFR_TREE_WIDTH = 11

SHEET_TZ = ZoneInfo("America/Los_Angeles")

SUNMINT_REPO = "TrueSightDAO/sunmint"
TELEGRAM_CHAT_ID = "-1002190388985"
TELEGRAM_TOKEN_ENV = "DAO_PROTOCOL_TELEGRAM_API_TOKEN"


def _telegram_token() -> str:
    """The Telegram bot token, or '' -- absent means notify/upload are skipped."""
    return os.environ.get(TELEGRAM_TOKEN_ENV, "").strip()


PROCESSED_BY = "Edgar native (KAN-284)"
CLAIMED_BY = "Edgar native (KAN-284) - claimed"
RELEASED_BY = "Edgar native (KAN-284) - released to Apps Script"

# The SAME marker shape on the private `cfr program` tab, which has its OWN belts:
# telegram_update_id (B) and request_transaction_id (K). Claiming the SunMint row
# does nothing to that cron, so each target needs its own marker.
CFR_COL_UPDATE_ID = 1
CFR_COL_STATUS = 9
CFR_COL_TX = 10
CFR_CLAIMED_BY = "Edgar native (KAN-284) - claimed"
CFR_RELEASED_BY = "Edgar native (KAN-284) - released to Apps Script"

# GAS re-reads Telegram Chat Logs on every trigger, so a row that has not landed
# yet is simply retried. We have already claimed, so we must NOT just return.
NO_CHAT_ROW_REASON = "no Telegram Chat Logs row for this update id"

# --- SunMint Tree Planting columns, 0-based (identical to the Apps Script) ----
COL_UPDATE_ID = 0  # A
COL_CHAT_ID = 1  # B
COL_CHAT_NAME = 2  # C
COL_MESSAGE_ID = 3  # D
COL_CONTRIB_HANDLE = 4  # E
COL_CONTRIBUTION = 5  # F
COL_STATUS_DATE = 6  # G
COL_FILE_IDS = 7  # H
COL_PHOTO_URL = 8  # I
COL_CONTRIBUTOR_NAME = 9  # J
COL_LATITUDE = 10  # K
COL_LONGITUDE = 11  # L
COL_STATUS = 12  # M
COL_SPECIES = 13  # N
COL_COMMIT_URL = 14  # O
COL_COST = 15  # P
COL_PLANTING_TIME = 16  # Q
COL_LINKED_QR = 17  # R (owned by the link handler)
COL_LINKED_AT = 18  # S (owned by the link handler)
COL_PLOT_ID = 19  # T
COL_SUBMISSION_SOURCE = 20  # U
COL_REQUEST_TX = 21  # V
COL_SIGNATURE = 22  # W
SUNMINT_WIDTH = 23

# No new sheet columns without Gary's OK: this flow writes A..W and nothing
# past W. The Apps Script's "Payment Event Ref" cell collides with col U, whose
# live header is "Submission Source" and which the CFR work owns -- that
# collision belongs to the payout flow to settle, so it is not written here.

STATUS_NEW = "NEW"
STATUS_INVALID = "INVALID"
NA = "N/A"
UNKNOWN = "Unknown"

# --- reconciliation literals (Main Ledger) -----------------------------------
RECON_PURCHASED_LITERAL = "Cacao Tree Purchased - Not Planted"
RECON_PLANTED_UNASSIGNED_LITERAL = "Cacao Tree Planted - Unassigned"
RECON_TO_BE_PAID_LITERAL = "Cacao Tree - To Be Paid For"
RECON_CFR_PROGRAM_ACCOUNT = "CFR Anapu Farmer Payouts"
RECON_CFR_ORIGIN_HOST = "cfr.truesight.me"

_RE_SIGNATURE = re.compile(r"My Digital Signature: ([^\n]+)")
_RE_PHOTO_URL = re.compile(r"- Photo URL: (.+)$", re.M)
_RE_FILENAME = re.compile(r"- Photo URL: .+\/([^\/]+\.(?:jpg|jpeg|png|gif))$", re.M)
_RE_TXID = re.compile(r"Request Transaction ID:\s*([^\n]+)", re.I)


@dataclass(frozen=True)
class TreePlanting:
    """One parsed ``[TREE PLANTING EVENT]`` message."""

    latitude: str
    longitude: str
    photo_url: str
    species: str
    cost: str
    planting_time: str
    plot_id: str
    public_signature: str
    request_tx_id: str
    status: str
    submission_source: str = ""


def _field(text: str, label: str) -> str:
    """``- <label>: <value>`` as a trimmed string, or '' when absent."""
    match = re.search(rf"^- {re.escape(label)}: (.+)$", text, re.M)
    return match.group(1).strip() if match else ""


def _coord(text: str, label: str) -> str:
    """A coordinate, or 'N/A' when blank or non-numeric.

    Splitting on ``\\r?\\n`` matters: contribution text is stored with CRLF
    separators, so a blank ``- Latitude: `` line otherwise yields ``"\\r"`` --
    truthy -- and slips past the evidence gate as NEW (registry row 1406,
    2026-12-17).
    """
    match = re.search(rf"^- {re.escape(label)}:(.*)$", text, re.M)
    value = match.group(1).strip() if match else ""
    if value == "":
        return NA
    try:
        float(value)
    except ValueError:
        return NA
    return value


def parse(message: str | None) -> TreePlanting:
    """Parse the contribution text into its fields. Never raises."""
    text = message or ""
    latitude = _coord(text, "Latitude")
    longitude = _coord(text, "Longitude")
    photo = _RE_PHOTO_URL.search(text)
    photo_url = photo.group(1).strip() if photo else NA
    signature = _RE_SIGNATURE.search(text)
    txid = _RE_TXID.search(text)

    # Evidence gate: a planting with no latitude, no longitude or no photo cannot
    # be verified on the map -- INVALID, so it never reaches the tree index.
    status = STATUS_INVALID if NA in (latitude, longitude, photo_url) else STATUS_NEW
    return TreePlanting(
        latitude=latitude,
        longitude=longitude,
        photo_url=photo_url,
        species=_field(text, "Species") or UNKNOWN,
        cost=_field(text, "Cost") or NA,
        planting_time=_field(text, "Planting Time") or NA,
        plot_id=_field(text, "Plot ID"),
        public_signature=signature.group(1).strip() if signature else NA,
        request_tx_id=txid.group(1).strip() if txid else "",
        status=status,
        submission_source=_field(text, "Submission Source"),
    )


def photo_filename(photo_url: str) -> str:
    """The attachment filename carried in the Photo URL, or ''."""
    match = _RE_FILENAME.search(f"- Photo URL: {photo_url}")
    return match.group(1) if match else ""


def is_cfr_origin(contribution_made: str) -> bool:
    """True when the submission came from the CFR program host.

    Unsigned CFR plantings book against the program account rather than a farmer.
    """
    match = re.search(r"^- Submission Source:\s*(\S+)", contribution_made or "", re.M)
    if not match:
        return False
    # group(1) is the WHOLE url token; origin_host() strips scheme/port/path.
    # Comparing the raw token to the bare host is never True, which silently
    # booked CFR-origin plantings under Unknown instead of the program account.
    return origin_host(match.group(1)) == RECON_CFR_ORIGIN_HOST


# --- CFR program mirror ------------------------------------------------------


def cfr_program_spreadsheet_id() -> str:
    """The private ``cfr program`` sheet id, from the environment.

    Mirrors ``payoutRegCfrProgramSpreadsheet_()``, which reads a Script Property
    and THROWS when it is unset. We must not throw: a missing id may only disable
    the mirror, never fail the SunMint append or the caller's request.
    """
    return os.environ.get(CFR_SPREADSHEET_ENV, "").strip()


def cfr_key_path() -> str | None:
    """Service-account key for the CFR sheet; None falls back to Edgar's default key."""
    return os.environ.get(CFR_SA_JSON_ENV, "").strip() or None


def pk_hash(public_signature: str) -> str:
    """``pk-`` + first 12 chars of base64url(sha256(base64-decoded pubkey)).

    Must match the browser + Python + credentialing implementations
    (``paDerivePkHash``) exactly. Returns '' on any error so a malformed
    signature cannot break ingest.
    """
    key = str(public_signature or "").strip()
    if not key or key == NA:
        return ""
    try:
        digest = hashlib.sha256(base64.b64decode(key)).digest()
    except Exception:
        return ""
    return "pk-" + base64.urlsafe_b64encode(digest).decode("ascii")[:12]


def canonical_tree_id(update_id, message_id) -> str:
    """The canonical per-tree id: the ``Edgar_``-shaped value, col D preferred.

    Col A is systematically +1 on Edgar-direct rows, so keying on A alone made
    the DApp tree picker return ids it never selects.
    """
    a = str(update_id or "").strip()
    d = str(message_id or "").strip()
    if d.startswith("Edgar_"):
        return d
    if a.startswith("Edgar_"):
        return a
    return a or d


def origin_host(submission_source: str) -> str:
    """The host part of a Submission Source value, lowercased, port stripped."""
    s = str(submission_source or "").strip()
    if not s:
        return ""
    match = re.match(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://([^/\s]+)", s)
    if not match:
        return s.split("/")[0].lower()
    return re.sub(r":\d+$", "", match.group(1)).lower()


def cfr_clean(value) -> str:
    """Trim, treating the "(pending ...)" / "N/A" placeholders as empty."""
    s = str("" if value is None else value).strip()
    if not s:
        return ""
    if re.match(r"^\(pending[^)]*\)$", s, re.I) or re.match(r"^n/a$", s, re.I):
        return ""
    return s


def cfr_tree_row(chat: list, parsed: "TreePlanting", update_id: str) -> list:
    """The 11-column ``cfr program`` / ``tree planting`` row, in append order."""
    message_id = chat[3] if len(chat) > 3 else ""
    stamp = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    return [
        stamp,
        str(update_id or ""),
        pk_hash(parsed.public_signature),
        canonical_tree_id(update_id, message_id),
        cfr_clean(parsed.species),
        cfr_clean(parsed.latitude),
        cfr_clean(parsed.longitude),
        cfr_clean(parsed.photo_url),
        cfr_clean(parsed.submission_source),
        CFR_STATUS_RECORDED,
        cfr_clean(parsed.request_tx_id),
    ]


def cfr_seen_tx(spreadsheet_id: str, request_tx_id: str) -> bool:
    """Transaction-level dedupe for the CFR ``tree planting`` tab.

    The same tree may be re-posted under a NEW update id, so keying on the update
    id alone double-counts one transaction. The txid alone is the key.
    """
    tx = str(request_tx_id or "").strip()
    if not tx:
        return False
    rows = _rows(spreadsheet_id, CFR_TAB, key_path=cfr_key_path())
    headers = rows[0] if rows else []
    idx = _header_index(headers, "request_transaction_id")
    if idx < 0:
        return False
    # Our own claim stub carries this txid too -- without this the mirror would
    # read its own marker as "already mirrored" and the row would never land.
    return any(
        len(r) > idx and str(r[idx]).strip() == tx and not _cfr_is_claim_stub(r) for r in rows[1:]
    )


def mirror_cfr(chat: list, parsed: "TreePlanting", update_id: str) -> bool:
    """Mirror a CFR-origin planting into the private ``cfr program`` sheet.

    No-op (returns False) unless the submission came through cfr.truesight.me --
    the SS11.5 attribution gate. Without it every public SunMint planting would
    be copied into the private sheet.
    """
    if origin_host(parsed.submission_source) != RECON_CFR_ORIGIN_HOST:
        logger.info("cfr mirror: not a CFR-origin submission; skipping")
        return False
    spreadsheet_id = cfr_program_spreadsheet_id()
    if not spreadsheet_id:
        logger.warning(
            "cfr mirror: %s is unset -- CFR mirror skipped (SunMint row still written)",
            CFR_SPREADSHEET_ENV,
        )
        return False
    if cfr_seen_tx(spreadsheet_id, parsed.request_tx_id):
        logger.info("cfr mirror: transaction already mirrored; skipping")
        return False
    row = cfr_tree_row(chat, parsed, update_id)
    stub_row = _cfr_stub_row(spreadsheet_id, update_id)
    if stub_row is not None:
        # Complete the claim IN PLACE: appending beside the stub would leave two
        # rows sharing this txid on the tab the CFR cron dedupes against.
        sheets.batch_update(
            spreadsheet_id,
            [{"range": f"{_q(CFR_TAB)}!A{stub_row}:K{stub_row}", "values": [row]}],
            key_path=cfr_key_path(),
        )
        return True
    sheets.append_row(spreadsheet_id, f"{_q(CFR_TAB)}!A:K", row, key_path=cfr_key_path())
    return True


def col_letter(index0: int) -> str:
    """0-based column index to its A1 letter."""
    letters = ""
    index = index0
    while True:
        letters = chr(ord("A") + index % 26) + letters
        index = index // 26 - 1
        if index < 0:
            return letters


def _q(tab: str) -> str:
    return "'" + tab.replace("'", "''") + "'"


def _header_index(headers: list, label: str) -> int:
    """0-based index of a header label (case/space-insensitive), or -1."""
    wanted = label.strip().lower()
    for i, value in enumerate(headers or []):
        if str(value or "").strip().lower() == wanted:
            return i
    return -1


def _rows(spreadsheet_id: str, tab: str, key_path: str | None = None) -> list[list]:
    return sheets.get_values(spreadsheet_id, f"{_q(tab)}!A:AZ", key_path=key_path) or []


def _is_claim_stub(row: list) -> bool:
    """True for a row THIS module wrote as a claim marker, never a real planting.

    The stub lives in the SunMint tab (it has to -- that tab is the only surface
    the Apps Script cron dedupes on), which means it also lands in the belts the
    native flow itself reads. Without this filter a claim would make its own
    event look like a duplicate: ``is_seen`` would return True at the top of
    ``runner._run_one`` and the flow would return DUPLICATE having written
    nothing at all.
    """
    return _cell(row, COL_STATUS).strip() in (CLAIMED_BY, RELEASED_BY)


def _without_stubs(rows: list) -> list:
    """Drop this module's own claim markers from a belt read."""
    return [r for r in rows if not _is_claim_stub(r)]


def find_txids(spreadsheet_id: str) -> set[str]:
    """The set of request_transaction_id values already on the SunMint tab."""
    rows = _rows(spreadsheet_id, SUNMINT_TAB)
    headers = rows[0] if rows else []
    idx = _header_index(headers, "request_transaction_id")
    if idx < 0:
        return set()
    return {
        str(r[idx]).strip()
        for r in _without_stubs(rows[1:])
        if len(r) > idx and str(r[idx]).strip()
    }


def is_seen(text: str) -> bool:
    """Dedupe probe: has this signed Request Transaction ID already been written?"""
    parsed = parse(text)
    if not parsed.request_tx_id:
        return False
    return parsed.request_tx_id in find_txids(OPS_SHEET_ID)


def dedupe_key(text: str) -> str:
    """The stable NON-PII join key for the shadow log (the signed txid hash)."""
    return parse(text).request_tx_id


def resolve_contributor(contributors_rows: list[list], public_signature: str) -> str:
    """Match a contributor name by public signature (col E) -- 'Unknown' if none."""
    if public_signature and public_signature != NA:
        for row in contributors_rows:
            if len(row) > 4 and str(row[4]).strip() == public_signature:
                return str(row[0]).strip() or UNKNOWN
    return UNKNOWN


def _status_date() -> str:
    return datetime.now(SHEET_TZ).strftime("%Y%m%d")


def _today() -> str:
    return datetime.now(SHEET_TZ).strftime("%Y-%m-%d")


# --- claim / release: the cron's OWN dedupe markers, in its own tab ----------
#
# The Apps Script cron reads no external ledger -- it dedupes on the SunMint tab
# (col D message id, col V request transaction id). So that is where the claim
# has to live. handle() completes the stub IN PLACE; a second row sharing the
# txid would trip tplResolveSunmintRowIndex_'s ambiguity guard.


def _cfr_is_claim_stub(row: list) -> bool:
    """True for our own CFR marker row (claimed OR released)."""
    return _cell(row, CFR_COL_STATUS).strip() in (CFR_CLAIMED_BY, CFR_RELEASED_BY)


def _cfr_stub_row(spreadsheet_id: str, update_id: str) -> int | None:
    """1-based CFR row that is OUR claim stub for ``update_id``, or None."""
    if not str(update_id or "").strip():
        return None
    rows = _rows(spreadsheet_id, CFR_TAB, key_path=cfr_key_path())
    for offset, row in enumerate(rows[1:]):
        if str(_cell(row, CFR_COL_UPDATE_ID)).strip() != str(update_id).strip():
            continue
        if _cfr_is_claim_stub(row):
            return offset + 2
    return None


def claim_cfr(meta: IntakeMeta) -> None:
    """Append the CFR stub carrying THAT cron's own two dedupe belts.

    The private ``cfr program`` cron never reads the SunMint tab -- it dedupes on
    telegram_update_id (B) and request_transaction_id (K) of its OWN tab -- so the
    SunMint claim alone leaves the CFR target open. No-op unless the sheet id is
    set and the submission is CFR-origin; without the id there is nowhere to write
    and the CFR cron simply keeps the event.
    """
    spreadsheet_id = cfr_program_spreadsheet_id()
    if not spreadsheet_id:
        return
    parsed = parse(meta.text or "")
    if origin_host(parsed.submission_source) != RECON_CFR_ORIGIN_HOST:
        return
    row = [""] * CFR_TREE_WIDTH
    row[CFR_COL_UPDATE_ID] = meta.update_id
    row[CFR_COL_STATUS] = CFR_CLAIMED_BY
    row[CFR_COL_TX] = cfr_clean(parsed.request_tx_id)
    sheets.append_row(spreadsheet_id, f"{_q(CFR_TAB)}!A:K", row, key_path=cfr_key_path())


def release_cfr(update_id: str) -> None:
    """Blank both CFR belts so that cron picks the event up instead."""
    spreadsheet_id = cfr_program_spreadsheet_id()
    if not spreadsheet_id:
        return
    row = _cfr_stub_row(spreadsheet_id, update_id)
    if row is None:
        return
    sheets.batch_update(
        spreadsheet_id,
        [
            {"range": f"{_q(CFR_TAB)}!B{row}", "values": [[""]]},
            {"range": f"{_q(CFR_TAB)}!K{row}", "values": [[""]]},
            {"range": f"{_q(CFR_TAB)}!J{row}", "values": [[CFR_RELEASED_BY]]},
        ],
        key_path=cfr_key_path(),
    )


def _stub_row(update_id: str) -> int | None:
    """1-based SunMint row whose col A is ``update_id``, or None."""
    if not str(update_id or "").strip():
        return None
    values = sheets.get_values(OPS_SHEET_ID, f"{_q(SUNMINT_TAB)}!A2:A") or []
    for offset, row in enumerate(values):
        if row and str(row[0]).strip() == str(update_id).strip():
            return offset + 2
    return None


def _tx_column() -> int:
    """0-based ``request_transaction_id`` column on the SunMint tab (default V)."""
    rows = _rows(OPS_SHEET_ID, SUNMINT_TAB)[:1]
    header = [str(h) for h in rows[0]] if rows else []
    index = _header_index(header, "request_transaction_id")
    return index if index >= 0 else COL_REQUEST_TX


def claim(meta: IntakeMeta) -> None:
    """Append the stub carrying the Apps Script cron's own two dedupe belts.

    Written BEFORE the intake row exists, so the cron -- which reads the SunMint
    tab on every trigger -- sees the txid and the message id and skips this event.
    """
    header = _rows(OPS_SHEET_ID, SUNMINT_TAB)[:1]
    labels = [str(h) for h in header[0]] if header else []
    width = max(SUNMINT_WIDTH, len(labels))
    row = [""] * width
    row[COL_UPDATE_ID] = meta.update_id
    row[COL_MESSAGE_ID] = meta.message_id
    row[COL_STATUS] = CLAIMED_BY
    tx_index = _header_index(labels, "request_transaction_id")
    if tx_index < 0:
        tx_index = COL_REQUEST_TX
    parsed = parse(meta.text or "")
    if parsed.request_tx_id and tx_index < width:
        row[tx_index] = parsed.request_tx_id
    sheets.append_row(OPS_SHEET_ID, f"{_q(SUNMINT_TAB)}!A:W", row)
    try:
        claim_cfr(meta)
    except Exception:
        # The SunMint claim already landed. An unclaimable CFR tab only means that
        # cron still owns the CFR row -- never fail the request over it.
        logger.exception("cfr claim stub failed; the CFR cron keeps that target")


def open_claims() -> list[str]:
    """KAN-312: update ids whose SunMint stub is still exactly CLAIMED (col M)."""
    rows = _rows(OPS_SHEET_ID, SUNMINT_TAB)
    return [
        _cell(row, COL_UPDATE_ID)
        for i, row in enumerate(rows)
        if i and _cell(row, COL_STATUS).strip() == CLAIMED_BY and _cell(row, COL_UPDATE_ID)
    ]


def release(meta: IntakeMeta) -> None:
    """Blank every belt the Apps Script cron reads, so it re-picks this event.

    D (message id), H (file ids) and the tx column are the three belts
    ``getProcessedMessageIds`` / ``getProcessedFileIds`` /
    ``getProcessedRequestTxIds_`` read. H is blanked too because a partially
    applied completion can have set it already -- leaving it behind would let
    the cron skip the event forever with nothing written.
    """
    row = _stub_row(meta.update_id)
    if row is None:
        return
    status = (sheets.get_values(OPS_SHEET_ID, f"{_q(SUNMINT_TAB)}!M{row}:M{row}") or [[""]])[0]
    if (status[0] if status else "").strip() != CLAIMED_BY:
        # handle() already completed this row in place (M is NEW/INVALID now). Blanking
        # its belts would hand a WRITTEN tree back to the cron, which would then write
        # it a second time (a duplicate tree plus a second reconcile booking). Leave it.
        logger.error(
            "tree_planting: release after completion for %s (row %s) -- not releasing; "
            "check the reconcile booking for that row by hand",
            meta.update_id,
            row,
        )
        return
    sheets.batch_update(
        OPS_SHEET_ID,
        [
            {"range": f"{_q(SUNMINT_TAB)}!A{row}", "values": [[""]]},
            {"range": f"{_q(SUNMINT_TAB)}!D{row}", "values": [[""]]},
            {"range": f"{_q(SUNMINT_TAB)}!H{row}", "values": [[""]]},
            {"range": f"{_q(SUNMINT_TAB)}!{col_letter(_tx_column())}{row}", "values": [[""]]},
            {"range": f"{_q(SUNMINT_TAB)}!M{row}", "values": [[RELEASED_BY]]},
        ],
    )
    try:
        release_cfr(meta.update_id)
    except Exception:
        logger.exception("cfr claim stub release failed")


# --- the reconciliation booking (Main Ledger) --------------------------------


def reconcile(
    spreadsheet_id: str,
    contributor_name: str,
    sunmint_row: int | None,
    cfr_origin: bool,
) -> dict:
    """Book the farmer settlement on ``offchain transactions``.

    Path A -- an open ``Cacao Tree Purchased - Not Planted`` balance exists: FIFO
    consume one unit and book ``+1 Cacao Tree Planted - Unassigned``.
    Path B -- no open balance: book the liability ``+1 Cacao Tree - To Be Paid For``.

    Idempotent: a reconciliation row whose Description names this SunMint row
    short-circuits, so a re-fire never double-books.
    """
    account = contributor_name
    if cfr_origin and (not account or account == UNKNOWN):
        account = RECON_CFR_PROGRAM_ACCOUNT
    if not account or account == UNKNOWN:
        return {"booked": False, "reason": "no verified contributor name"}

    rows = _rows(spreadsheet_id, OFFCHAIN_TAB)
    marker = f"SunMint Tree Planting row {sunmint_row}" if sunmint_row else ""

    purchases: list[int] = []
    balance = 0.0
    consumed = 0.0
    for i, row in enumerate(rows[1:], start=2):
        cell = [str(c) if c is not None else "" for c in (row + [""] * 5)[:5]]
        if marker and marker in cell[1]:
            return {"booked": False, "reason": f"already reconciled ({marker})"}
        if cell[4].strip() != RECON_PURCHASED_LITERAL:
            continue
        if cell[2].strip() != account:
            continue
        try:
            amount = float(cell[3])
        except (TypeError, ValueError):
            continue
        balance += amount
        if amount > 0:
            purchases.append(i)
        elif amount < 0:
            consumed += -amount

    ref = ""
    if balance >= 1:
        idx = min(round(consumed), len(purchases) - 1) if purchases else 0
        source = purchases[idx] if purchases else None
        ref = find_purchase_ref(source) if source else ""
        desc = (
            f"SunMint farmer settlement (system): -1 {RECON_PURCHASED_LITERAL} / "
            f"+1 {RECON_PLANTED_UNASSIGNED_LITERAL} for {account} "
            f"\u2014 matched planting confirmation (SunMint Tree Planting row {sunmint_row})"
            + (f" against purchase {ref}" if ref else "")
        )
        new_rows = [
            [_today(), desc, account, -1, RECON_PURCHASED_LITERAL, "", "N"],
            [_today(), desc, account, 1, RECON_PLANTED_UNASSIGNED_LITERAL, "", "N"],
        ]
    else:
        desc = (
            f"SunMint farmer settlement (system): +1 {RECON_TO_BE_PAID_LITERAL} "
            f"for {account} \u2014 planting confirmation with no open purchase "
            f"balance (SunMint Tree Planting row {sunmint_row})"
        )
        new_rows = [[_today(), desc, account, 1, RECON_TO_BE_PAID_LITERAL, "", "N"]]

    for row_values in new_rows:
        sheets.append_row(spreadsheet_id, f"{_q(OFFCHAIN_TAB)}!A:G", row_values)

    # The Apps Script also cites this settlement in the SunMint row's "Payment
    # Event Ref" cell -- col U, whose live header is "Submission Source" (owned
    # by the CFR work). Not written here: the collision belongs to the payout
    # flow, and this port adds no columns past W.
    return {"booked": True, "path": "A" if balance >= 1 else "B", "ref": ref}


def find_purchase_ref(offchain_row: int) -> str:
    """Join an Asset Receipts audit row back to its [ASSET RECEIPT EVENT] id.

    Mirrors the Apps Script ``findPurchaseRefForOffchainRow_(offchainRowNumber)``:
    the Asset Receipts tab's col F (0-based 5) holds the *offchain row number*,
    and col A holds the Telegram Update ID that names the receipt event. Passing
    a spreadsheet id here (as an earlier draft did) never matches and silently
    returns "" -- so the settlement row would lose its "against purchase" cite.
    """
    rows = _rows(OPS_SHEET_ID, ASSET_RECEIPTS_TAB)
    target = str(offchain_row).strip()
    for row in rows[1:]:
        cell = [str(c) if c is not None else "" for c in (row + [""] * 7)[:7]]
        if cell[5].strip() == target and cell[0].strip():
            return f"[ASSET RECEIPT EVENT] {cell[0].strip()}"
    return ""


# --- the handler --------------------------------------------------------------


def _cell(row: list, index: int) -> str:
    """``row[index]`` as a string, '' when the row is short or the cell is null."""
    if len(row) > index and row[index] is not None:
        return str(row[index])
    return ""


def _chat_rows() -> list[list]:
    """The Telegram Chat Logs data rows (row 2 onward) -- the GAS ``dataRange``."""
    return _rows(OPS_SHEET_ID, CHAT_LOGS_TAB)[1:]


def processed_file_ids() -> set[str]:
    """Col H (Telegram File IDs) of the SunMint tab, minus blank/``N/A``."""
    rows = _rows(OPS_SHEET_ID, SUNMINT_TAB)
    return {_cell(r, COL_FILE_IDS).strip() for r in _without_stubs(rows[1:])} - {"", NA}


def processed_message_ids() -> set[str]:
    """Col D (Message ID) of the SunMint tab -- the secondary dedup guard."""
    rows = _rows(OPS_SHEET_ID, SUNMINT_TAB)
    return {_cell(r, COL_MESSAGE_ID).strip() for r in _without_stubs(rows[1:])} - {""}


def processed_request_tx_ids() -> set[str]:
    """Col V (request_transaction_id) -- the PRIMARY dedup key."""
    return find_txids(OPS_SHEET_ID)


def build_row(
    chat: list,
    parsed: TreePlanting,
    contributor_name: str,
    photo_url: str,
    file_id: str,
    commit_url: str,
) -> list:
    """The A..W row the Apps Script appends.

    Columns A..T are POSITIONAL (the GAS reads ``row[0..]``, not by header), then
    the txid/signature tail spans past T with gap columns left blank. U stays
    blank: the live header calls it ``Submission Source`` and the CFR work owns it.
    """
    return [
        _cell(chat, 0),  # A Telegram Update ID
        _cell(chat, 1),  # B Chatroom ID
        _cell(chat, 2),  # C Chatroom Name
        _cell(chat, 3),  # D Message ID
        _cell(chat, 4),  # E Contributor Handle
        _cell(chat, 6),  # F Contribution Made
        _cell(chat, 11),  # G Status date -- copied from the source row, NOT stamped
        file_id,  # H File ID
        photo_url,  # I Photo URL
        # J Contributor Name -- the live writer leaves this blank when the
        # signature resolves to nobody; the GAS literal wrote 'Unknown' there.
        "" if contributor_name == UNKNOWN else contributor_name,  # J
        parsed.latitude,  # K
        parsed.longitude,  # L
        parsed.status,  # M
        parsed.species,  # N
        commit_url,  # O GitHub Commit URL
        parsed.cost,  # P
        parsed.planting_time,  # Q
        "",  # R Linked QR Code (link handler owns it)
        "",  # S Linked At (link handler owns it)
        parsed.plot_id,  # T
        "",  # U Submission Source (CFR work owns it)
        parsed.request_tx_id,  # V
        parsed.public_signature,  # W
    ]


def notify(row_values: list, sunmint_row: int) -> None:
    """Post the planting alert to the SunMint chat (``sendTreePlantingNotification``).

    Skips (and logs) when no Telegram token is configured -- exactly what the GAS
    does at its top guard. The audit row is written either way.
    """
    token = _telegram_token()
    if not token:
        logger.info("tree planting notification skipped: no Telegram token configured")
        return
    text = (
        "\U0001f333 New Tree Planting Event Recorded\n\n"
        f"Tree Planting Row: {sunmint_row}\n"
        f"Telegram Update ID: {row_values[0]}\n"
        f"Chatroom ID: {row_values[1]}\n"
        f"Chatroom Name: {row_values[2]}\n"
        f"Message ID: {row_values[3]}\n"
        f"Contributor Handle: {row_values[4]}\n"
        f"Contributor Name: {row_values[9]}\n"
        f"Photo URL: {row_values[8]}\n"
        f"Location: {row_values[10]}, {row_values[11]}\n"
        f"Species: {row_values[13]}\n"
        f"Cost: {row_values[14]}\n"
        f"Planting Time: {row_values[15]}\n\n"
        "Review here: https://www.agroverse.shop/trees-planted"
    )
    try:
        requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML"},
            timeout=30,
        )
    except Exception:
        logger.exception("tree planting notification failed")


def upload_photo(file_id: str, filename: str, contribution: str) -> str:
    """Download a Telegram file and commit it to ``TrueSightDAO/sunmint``.

    Returns the commit URL, or '' when the file already exists, the token is not
    configured, or anything fails -- the GAS swallows per-file errors the same way
    so one bad attachment cannot abort the row.

    The byte upload does not feed the evidence gate: ``photoUrl`` comes from the
    event text, so a failed upload only leaves col O empty.
    """
    token = _telegram_token()
    if not token:
        logger.info("photo upload skipped: no Telegram token configured (file_id=%s)", file_id)
        return ""
    try:
        meta = requests.get(
            f"https://api.telegram.org/bot{token}/getFile",
            params={"file_id": file_id},
            timeout=30,
        ).json()
        if not meta.get("ok"):
            logger.warning("getFile failed for %s: %s", file_id, meta.get("description"))
            return ""
        blob = requests.get(
            f"https://api.telegram.org/file/bot{token}/{meta['result']['file_path']}",
            timeout=60,
        ).content
        return _put_sunmint_image(blob, filename, contribution)
    except Exception:
        logger.exception("photo upload failed for file_id=%s", file_id)
        return ""


def _put_sunmint_image(blob: bytes, filename: str, contribution: str) -> str:
    """PUT ``images/<filename>`` into the sunmint repo; '' when it already exists."""
    from ..config import get_settings

    pat = get_settings().github_pat
    if not pat:
        logger.info("photo upload skipped: no GitHub PAT configured")
        return ""
    url = f"https://api.github.com/repos/{SUNMINT_REPO}/contents/images/{filename}"
    headers = {"Authorization": f"token {pat}", "Accept": "application/vnd.github.v3+json"}
    if requests.get(url, headers=headers, timeout=30).status_code == 200:
        logger.info("photo already in %s: %s", SUNMINT_REPO, filename)
        return ""
    response = requests.put(
        url,
        headers=headers,
        json={"message": contribution, "content": base64.b64encode(blob).decode("ascii")},
        timeout=60,
    )
    if response.status_code not in (200, 201):
        logger.warning("GitHub upload failed for %s: %s", filename, response.text[:200])
        return ""
    return response.json()["commit"]["html_url"]


def _last_data_row(rows: list[list]) -> int:
    """The 1-based index of the last row carrying any value.

    This is Apps Script's ``getLastRow()``, NOT ``len(rows)``. The range we read
    back includes the tab formatted-but-empty tail (live tab: 1538 rows returned
    for ~197 rows of data), so ``len(rows)`` names a row that does not exist --
    and that number is embedded in the reconciliation idempotency marker
    (``SunMint Tree Planting row N``) and recorded on the tracking tab, so a
    wrong value makes the settlement un-findable and un-dedupable.
    """
    for offset in range(len(rows) - 1, -1, -1):
        if any(str(c).strip() for c in rows[offset]):
            return offset + 1
    return 1


SHADOW_NO_UPLOAD = "(shadow: photo not uploaded)"

SUNMINT_TREE_INDEX_REPO = "TrueSightDAO/sunmint"


def ping_tree_index_rebuild() -> bool:
    """Kick sunmint's tree-index rebuild so a new tree reaches trees/index.geojson.

    Best-effort and LAST in the run: a dispatch failure must never break ingest.
    Mirrors ``pingTreeIndexRebuild_``, including its own PAT lookup order -- the
    GAS reads Script Properties first and only then ``creds.GITHUB_API_TOKEN``,
    which is a DIFFERENT credential from the one the photo upload uses.
    """
    token = (
        os.environ.get("GH_PAT")
        or os.environ.get("SUNMINT_GH_PAT")
        or os.environ.get("DAO_PROTOCOL_GITHUB_PAT")
        or ""
    ).strip()
    if not token:
        logger.info("tree-index ping skipped: no GH PAT available")
        return False
    try:
        response = requests.post(
            f"https://api.github.com/repos/{SUNMINT_TREE_INDEX_REPO}/dispatches",
            json={"event_type": "tree-index-rebuild"},
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "User-Agent": "truesight-autopilot",
            },
            timeout=20,
        )
        logger.info("tree-index-rebuild ping -> %s", response.status_code)
        return response.status_code in (202, 204)
    except Exception as exc:  # noqa: BLE001 - best-effort, mirrors the GAS catch-all
        logger.info("tree-index-rebuild ping error: %s", exc)
        return False


@dataclass(frozen=True)
class Plan:
    """What a submission would write -- the evidence Gate B parity diffs.

    The Apps Script appends ONE SunMint row PER attached file (and falls back to
    the previous chat row's file when none is attached), so a plan carries a
    LIST of rows. Returning a bare bool -- as an earlier draft did -- would make
    every shadow entry record ``"plan": true`` and leave Gate B with nothing to
    diff, which is the exact blind spot shadow mode exists to close.
    """

    update_id: str = ""
    chat_row: int = 0
    rows: tuple = ()
    cfr_row: tuple = ()
    reason: str = ""


def _chat_lookup(all_rows: list[list], update_id: str) -> tuple[int, list]:
    """(1-based Chat Logs row, values) for this update id, or (0, [])."""
    for offset, row in enumerate(all_rows):
        if row and str(row[0]).strip() == str(update_id).strip():
            return offset + 2, row
    return 0, []


def _planned_row(
    chat: list,
    parsed: TreePlanting,
    contributor_name: str,
    photo_url: str,
    file_id: str,
    commit_url: str,
) -> dict:
    return {
        "file_id": file_id,
        "commit_url": commit_url,
        "reconcile": parsed.status == STATUS_NEW,
        "values": build_row(chat, parsed, contributor_name, photo_url, file_id, commit_url),
    }


def build_plan(ctx: NativeContext) -> Plan:
    """Compute what this submission would write, without writing it.

    Pure apart from the photo upload, which is skipped in shadow mode (a shadow
    run must not push to GitHub). Both Apps Script branches are here: the
    per-attached-file loop, and the previous-row fallback when a planting
    submission carries no file of its own.
    """
    text = ctx.text or ""
    if EVENT_TAG not in text:
        return Plan(reason="not a tree planting event")

    parsed = parse(text)
    if parsed.request_tx_id and parsed.request_tx_id in processed_request_tx_ids():
        return Plan(reason="request_transaction_id already processed")

    update_id = ctx.intake.update_id if ctx.intake else ""
    all_rows = _chat_rows()
    chat_row, chat = _chat_lookup(all_rows, update_id)
    if not chat:
        return Plan(reason=NO_CHAT_ROW_REASON)

    # Secondary guard (belt-and-braces): transport id already on the SunMint tab.
    message_id = _cell(chat, 3)
    if message_id and message_id in processed_message_ids():
        return Plan(reason="message id already processed")

    contribution = _cell(chat, 6)
    contributors_rows = _rows(MAIN_LEDGER_ID, CONTRIBUTORS_TAB)[1:]
    contributor_name = resolve_contributor(contributors_rows, parsed.public_signature)
    photo_url = parsed.photo_url
    filename_from_photo = photo_filename(photo_url) if photo_url != NA else ""

    seen_files = processed_file_ids()
    file_ids = [f.strip() for f in _cell(chat, 14).split(",") if f.strip()]
    rows: list[dict] = []

    if file_ids:
        for file_id in file_ids:
            if not file_id or file_id in seen_files:
                logger.info("file_id already processed: %s", file_id)
                continue
            name = filename_from_photo or f"{file_id}.jpg"
            commit_url = "" if ctx.dry_run else upload_photo(file_id, name, contribution)
            rows.append(
                _planned_row(
                    chat,
                    parsed,
                    contributor_name,
                    photo_url,
                    file_id,
                    commit_url or (SHADOW_NO_UPLOAD if ctx.dry_run else NA),
                )
            )
            # In-run dedup: the Apps Script pushes INSIDE the loop, so a file id
            # reused by a later source row in the same run cannot append twice.
            seen_files.add(file_id)
    else:
        # --- no attached files: fall back to the previous chat row's file ------
        file_id, commit_url = NA, NA
        index = chat_row - 2
        if index > 0:
            prev = all_rows[index - 1] if index - 1 < len(all_rows) else []
            prev_files = [f.strip() for f in _cell(prev, 14).split(",") if f.strip()]
            # Only a contribution-less previous row may donate its file, so an
            # unrelated planting's photo is never re-attributed to this one.
            if not _cell(prev, 6).strip() and prev_files:
                candidate = prev_files[0]
                if candidate and candidate not in seen_files:
                    file_id = candidate
                    # GAS: `filenameFromPhotoURL || "N/A"` -- the loop branch uses
                    # `fileId + '.jpg'` instead. The two branches deliberately differ;
                    # unifying them would change the committed filename.
                    name = filename_from_photo or NA
                    commit_url = "" if ctx.dry_run else upload_photo(candidate, name, contribution)
                    commit_url = commit_url or (SHADOW_NO_UPLOAD if ctx.dry_run else NA)
                else:
                    # candidate is non-empty by construction (prev_files is built
                    # from stripped non-blank entries), so this is the only
                    # remaining case: it is already on the SunMint tab.
                    logger.info("file_id from previous row already processed: %s", candidate)
        rows.append(_planned_row(chat, parsed, contributor_name, photo_url, file_id, commit_url))

    cfr_row: tuple = ()
    if origin_host(parsed.submission_source) == RECON_CFR_ORIGIN_HOST:
        cfr_row = tuple(cfr_tree_row(chat, parsed, update_id or _cell(chat, 0)))

    if not rows:
        return Plan(update_id=update_id, chat_row=chat_row, reason="no new file to plant against")
    return Plan(update_id=update_id, chat_row=chat_row, rows=tuple(rows), cfr_row=cfr_row)


def handle(ctx: NativeContext) -> Plan:
    """Compute the plan; in ``on`` mode write it and complete the claim row."""
    plan = build_plan(ctx)
    if ctx.dry_run:
        if plan.reason:
            logger.info("tree_planting: nothing to write (%s)", plan.reason)
        else:
            logger.info("shadow: would append %d SunMint row(s)", len(plan.rows))
        return plan
    if not plan.rows:
        if plan.reason == NO_CHAT_ROW_REASON:
            # GAS re-reads Telegram Chat Logs on EVERY trigger, so an intake row
            # that has not landed yet is simply picked up on the next one. We have
            # already claimed, and the Apps Script cron skips our stub forever --
            # so returning here would strand the event. Raise: the runner releases
            # the claim and GAS takes it.
            raise RuntimeError(
                f"{plan.reason} -- releasing the claim so the Apps Script cron retries it"
            )
        logger.info("tree_planting: nothing to write (%s)", plan.reason)
        if ctx.intake is not None:
            # Nothing was written (e.g. "message id already processed"), but the claim
            # stub was -- carrying this event's txid. Left behind it is a second
            # non-INVALID row for an already-recorded tree, which trips
            # tplResolveSunmintRowIndex_'s ambiguity guard and locks the tree out of
            # linking. Hand it back; the cron's own dedupe then skips it as today.
            release(ctx.intake)
        return plan

    stub_row = _stub_row(plan.update_id) if ctx.intake else None
    for position, planned in enumerate(plan.rows):
        if position == 0 and stub_row is not None:
            # Complete the claim IN PLACE. The stub already carries this tree's
            # txid; appending beside it would leave two non-INVALID rows sharing
            # that txid and lock the tree out of its QR bag for good.
            sheets.batch_update(
                OPS_SHEET_ID,
                [
                    {
                        "range": f"{_q(SUNMINT_TAB)}!A{stub_row}:W{stub_row}",
                        "values": [planned["values"]],
                    }
                ],
            )
            sunmint_row = stub_row
        else:
            sheets.append_row(OPS_SHEET_ID, f"{_q(SUNMINT_TAB)}!A:W", planned["values"])
            sunmint_row = _last_data_row(_rows(OPS_SHEET_ID, SUNMINT_TAB))
        # J is blank when unresolved, so fall back to the sentinel the
        # settlement guard expects ("no verified contributor name").
        contributor_name = _cell(planned["values"], COL_CONTRIBUTOR_NAME) or UNKNOWN
        if planned["reconcile"]:
            reconcile(
                OPS_SHEET_ID,
                contributor_name,
                sunmint_row,
                is_cfr_origin(_cell(planned["values"], COL_CONTRIBUTION)),
            )
        notify(planned["values"], sunmint_row)

    # The SECOND Apps Script target. Additive -- the SunMint rows above already
    # landed, and a CFR failure must not undo them or fail the request.
    try:
        mirror_cfr(
            _chat_lookup(_chat_rows(), plan.update_id)[1], parse(ctx.text or ""), plan.update_id
        )
    except Exception:
        # GAS would have written the CFR row, and it never will now -- our claim
        # stub carries that tab's two belts. Hand the CFR target back to its cron
        # rather than leave the event claimed and unmirrored.
        logger.exception("cfr mirror failed after the SunMint row was written")
        try:
            release_cfr(plan.update_id)
        except Exception:
            logger.exception("cfr claim stub release failed after a mirror error")

    # LAST, best-effort: we just appended, so nudge sunmint's tree index so the
    # tree reaches trees/index.geojson in minutes, not at the 06:00 UTC cron.
    try:
        ping_tree_index_rebuild()
    except Exception:
        logger.exception("tree-index ping failed after the SunMint row was written")
    return plan


SPEC = register(
    FlowSpec(
        name=FLOW,
        event_tags=(EVENT_TAG,),
        spreadsheet_id=OPS_SHEET_ID,
        handler=handle,
        dedupe_key=dedupe_key,
        claim=claim,
        release=release,
        open_claims=open_claims,
        seen=is_seen,
        replaces_actions=(GAS_ACTION, GAS_ACTION_CFR),
    )
)
