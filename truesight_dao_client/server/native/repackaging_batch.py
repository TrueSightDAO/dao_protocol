#!/usr/bin/env python3
r"""[REPACKAGING BATCH EVENT] handled natively in Edgar (KAN-302).

Python port of ``processRepackagingBatchesFromTelegramChatLogs_`` in the
agroverse-inventory Apps Script ``gas/repackaging-currency-ingest/Code.gs`` (the
``doGet?action=processRepackagingBatchesFromTelegramChatLogs`` cron).

What the Apps Script does, and what this module mirrors:

* scans ``Telegram Chat Logs`` (ops spreadsheet) from row 3 down, **column G only**,
  skipping every row that does not carry the ``[REPACKAGING BATCH EVENT]`` tag;
* per row reads ``- Request ID: <uuid>`` and ``- Batch Payload (base64 JSON): <b64>``,
  base64-decodes the payload and JSON-parses it -- :func:`parse`;
* dedupes on ``Currency Creation`` column B, matching the bare request id **or** the
  ``{request_id}#`` prefix the per-output rows carry -- :func:`request_id_present`.

The claim marker (why it looks like this)
=========================================

``requestIdExists_`` is the reader that decides whether the Apps Script cron skips a
batch, and it matches, in column B of ``Currency Creation``, either the bare request id
or anything starting with ``{request_id}#``. A claim therefore has to be published INTO
that same column, in a form that reader matches -- otherwise the cron re-processes a
batch Edgar has already taken.

:func:`claim` appends a row whose request-id cell is ``{request_id}#EDGAR CLAIMED``. That
is a ``requestIdExists_`` hit, so the cron backs off; and it is neither the bare id nor a
per-output key, so :func:`processed` (and therefore :func:`seen`) never mistakes our own
lock for a finished batch. :func:`release` clears that one cell, handing the batch back
to the cron -- and only ever clears a row that is STILL ``EDGAR CLAIMED``. A row already
resolved (bare id, or ``{id}#{n}`` written by a handler) is never un-marked: that would
re-expose a booked batch and double-post it (#236/#239).

The claim row carries the timestamp and the marker and nothing else -- no
``suggested_currency``, no ``unit_cost_usd``, no holder. Inventing those would make the
lock indistinguishable from a real currency definition downstream (see the 2026-09-18
'BRAZILIAN REIS' incident).

Scope of this change: :func:`parse`, the dedupe predicates, and :func:`claim` /
:func:`release`. ``handler`` is still ``None``, which is legal in :class:`FlowSpec` and
makes the runner report the flow as ``failed``, so it cannot look like a success while
it has no write path. The flow stays off by default
(``DAO_PROTOCOL_NATIVE_REPACKAGING_BATCH``); nothing here is armed.

Parity notes (kept deliberately, not bugs):

* both field regexes are the Apps Script's: case-sensitive and unanchored, so a row
  the cron would skip is skipped here too;
* ``\s*`` in both regexes may cross a newline, exactly as it does in JavaScript -- a
  value that spills onto the next line is captured, not rejected;
* the base64 capture stops at the first character outside ``[A-Za-z0-9+/=]``, so a
  payload with an embedded newline cannot decode. The Apps Script fails that row too,
  and the error string is the same;
* ``if (!data.request_id) data.request_id = requestId`` is reproduced: the bullet id
  wins only when the payload carries no request id. A *disagreement* is logged as a
  warning rather than silently resolved, because the two ids fan out to different
  composition files.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone

from ..sheets import base as sheets
from .base import FlowSpec, IntakeMeta, register

logger = logging.getLogger("dao_protocol.native.repackaging_batch")

FLOW = "repackaging_batch"
EVENT_TAG = "[REPACKAGING BATCH EVENT]"
GAS_ACTION = "processRepackagingBatchesFromTelegramChatLogs"
CLAIMED_BY = "Edgar native (KAN-302)"

# Spreadsheets and tabs (identical to the Apps Script defaults).
OPS_SHEET_ID = "1qbZZhf-_7xzmDTriaJVWj6OZshyQsFkdsAV8-pyzASQ"
MAIN_LEDGER_ID = "1GE7PUq-UT6x2rBN-Q2ksogbWpgyuh2SaxJyG_uEK6PU"
CHAT_LOGS_TAB = "Telegram Chat Logs"
CURRENCY_CREATION_TAB = "Currency Creation"
CURRENCIES_TAB = "Currencies"
SETTLEMENT_TAB = "Repackaging Settlement"

# Telegram Chat Logs: data starts at row 3 and the signed text lives in column G.
CHAT_LOGS_FIRST_ROW = 3
CHAT_LOGS_TEXT_COL0 = 6  # G

# Currency Creation, 0-based: A created_at_utc | B request_id | C suggested_currency
# | D unit_cost_usd | E holder | F per_output_json.
CC_COL_REQUEST_ID = 1  # B -- the dedupe key the Apps Script matches on
CURRENCY_CREATION_WIDTH = 6  # A:F

# Currencies (Main Ledger), 0-based. The Apps Script configures these as 1-based
# columns 2 / 14 / 15, i.e. B / N / O.
CURRENCIES_COL_UNIT_COST = 1  # B  cost_per_output_usd
CURRENCIES_COL_RAW_REQUEST = 13  # N  raw_request_text
CURRENCIES_COL_COMPOSITION_URL = 14  # O  composition JSON raw URL

COMPOSITIONS_DIR = "currency-compositions"

# The claim marker. ``requestIdExists_`` matches ``{id}`` or ``{id}#*`` in Currency
# Creation column B, so the marker must start with ``{id}#`` to silence the cron -- and
# must be neither the bare id nor a per-output key, so our own dedupe cannot read our
# lock as a finished batch.
STATUS_CLAIMED = "EDGAR CLAIMED"
CLAIM_SUFFIX = "#" + STATUS_CLAIMED

_REQUEST_ID_RE = re.compile(r"- Request ID:\s*(\S+)")
_PAYLOAD_RE = re.compile(r"- Batch Payload \(base64 JSON\):\s*([A-Za-z0-9+/=]+)")


def _q(tab: str) -> str:
    return "'" + tab.replace("'", "''") + "'"


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- parsing (the Apps Script scan loop + the input of processBatchData_) ---------


@dataclass
class BatchRequest:
    """One parsed ``[REPACKAGING BATCH EVENT]`` submission.

    ``is_batch_event`` is False for a row that merely happens to be scanned: the Apps
    Script ``continue``s on those, so they are skipped, never an error.
    """

    is_batch_event: bool = False
    row_number: int | None = None
    request_id: str | None = None
    payload_request_id: str | None = None
    payload_b64: str | None = None
    payload: dict[str, object] | None = None
    errors: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def is_actionable(self) -> bool:
        """Tag present and the payload decoded -- the GAS reached processBatchData_."""
        return self.is_batch_event and not self.errors


def _b64decode(value: str) -> bytes:
    """Port of ``Utilities.base64Decode``: tolerant of missing ``=`` padding only.

    The capture regex already guarantees the base64 alphabet, so padding is the only
    possible defect. A truncated payload still fails the JSON parse below.
    """
    return base64.b64decode(value + "=" * ((-len(value)) % 4))


def parse(message: str | None, row_number: int | None = None) -> BatchRequest:
    """Parse one ``Telegram Chat Logs`` cell (the Apps Script per-row scan body).

    Errors are the Apps Script's own strings, without the ``row N:`` prefix the caller
    adds: ``no Request ID``, ``no Batch Payload``, ``payload decode failed - <detail>``.
    """
    text = message or ""
    out = BatchRequest(row_number=row_number)
    if EVENT_TAG not in text:
        return out
    out.is_batch_event = True

    match = _REQUEST_ID_RE.search(text)
    if not match:
        out.errors.append("no Request ID")
        return out
    out.request_id = match.group(1).strip()

    payload_match = _PAYLOAD_RE.search(text)
    if not payload_match:
        out.errors.append("no Batch Payload")
        return out
    out.payload_b64 = payload_match.group(1)

    try:
        data = json.loads(_b64decode(out.payload_b64).decode("utf-8"))
    except (binascii.Error, ValueError, UnicodeDecodeError) as exc:
        out.errors.append(f"payload decode failed \u2014 {exc}")
        return out
    if not isinstance(data, dict):
        out.errors.append("payload decode failed \u2014 payload is not a JSON object")
        return out
    out.payload = data

    payload_id = data.get("request_id")
    out.payload_request_id = str(payload_id).strip() if payload_id else None
    if not out.payload_request_id:
        # GAS: if (!data.request_id) data.request_id = requestId;
        data["request_id"] = out.request_id
    elif out.payload_request_id != out.request_id:
        warning = (
            f"payload request_id {out.payload_request_id!r} disagrees with the "
            f"Request ID bullet {out.request_id!r}; the bullet id wins (Apps Script parity)"
        )
        out.warnings.append(warning)
        logger.warning("repackaging_batch: %s", warning)
    return out


# --- dedupe (port of requestIdExists_) -------------------------------------------


def request_id_present(request_id: str | None, existing: Iterable[object]) -> bool:
    """True when ``request_id`` is already keyed in Currency Creation column B.

    The exact ``requestIdExists_`` predicate: the bare id, **or** anything starting with
    ``{request_id}#`` (the per-output keys, and our own claim marker). This is what the
    Apps Script cron sees -- use :func:`processed` to ask whether a batch is finished.
    """
    want = (request_id or "").strip()
    if not want:
        return False
    prefix = want + "#"
    for raw in existing:
        value = str(raw or "").strip()
        if value == want or value.startswith(prefix):
            return True
    return False


def claim_marker(request_id: str | None) -> str:
    """The Currency Creation marker the Apps Script cron backs off from."""
    return f"{(request_id or '').strip()}{CLAIM_SUFFIX}"


def is_claim_key(value: object) -> bool:
    """True for OUR lock row -- a claim is not a finished batch."""
    return str(value or "").strip().endswith(CLAIM_SUFFIX)


def claimed(request_id: str | None, existing: Iterable[object]) -> bool:
    """True when Edgar already holds the claim on this request id."""
    want = (request_id or "").strip()
    if not want:
        return False
    marker = claim_marker(want)
    return any(str(raw or "").strip() == marker for raw in existing)


def processed(request_id: str | None, existing: Iterable[object]) -> bool:
    """True when a NON-claim key proves the batch was really booked.

    ``requestIdExists_`` cannot tell a lock from a result, so this does: the bare id
    (the Apps Script's own key) or a ``{id}#{n}`` per-output key count, our
    ``{id}#EDGAR CLAIMED`` lock does not. Without this split, claiming a batch would
    make :func:`seen` report it as already processed -- the self-block.
    """
    want = (request_id or "").strip()
    if not want:
        return False
    prefix = want + "#"
    for raw in existing:
        value = str(raw or "").strip()
        if value == want:
            return True
        if value.startswith(prefix) and not is_claim_key(value):
            return True
    return False


def _currency_creation_col_b() -> list[str]:
    """Column B of ``Currency Creation``, row-aligned (index 0 == row 1)."""
    rows = sheets.get_values(OPS_SHEET_ID, f"{_q(CURRENCY_CREATION_TAB)}!B:B") or []
    return [str(row[0]).strip() if row else "" for row in rows]


def currency_creation_request_ids() -> list[str]:
    """The non-empty request ids of ``Currency Creation`` column B (header dropped)."""
    return [value for value in _currency_creation_col_b()[1:] if value]


def seen(text: str) -> bool:
    """FlowSpec dedupe probe: is this batch already booked? A claim is not a booking."""
    request = parse(text)
    if not request.request_id:
        return False
    return processed(request.request_id, currency_creation_request_ids())


def dedupe_key(text: str) -> str:
    """Stable non-PII join key for the shadow log: the Request ID (a uuid)."""
    return parse(text).request_id or ""


# --- claim / release (the marker the Apps Script cron reads) ----------------------


def claim_row_values(request_id: str) -> list[str]:
    """The lock row: timestamp + marker, and no invented currency/unit-cost/holder."""
    return [_now_iso(), claim_marker(request_id)] + [""] * (CURRENCY_CREATION_WIDTH - 2)


def claim(meta: IntakeMeta) -> None:
    """Publish the ``{request_id}#EDGAR CLAIMED`` marker BEFORE any ledger write.

    The marker is a ``requestIdExists_`` hit, so the Apps Script cron skips the batch
    from here on. Anything unusable is RAISED, which leaves the batch entirely to Apps
    Script -- a claim on a row we cannot process would strand it.
    """
    request = parse(meta.text)
    if not request.is_batch_event:
        raise RuntimeError(f"repackaging_batch: refusing to claim a row with no {EVENT_TAG} tag")
    if request.errors or not request.request_id:
        detail = request.errors[0] if request.errors else "no Request ID"
        raise RuntimeError(f"repackaging_batch: refusing to claim an unusable row -- {detail}")

    request_id = request.request_id
    existing = currency_creation_request_ids()
    if claimed(request_id, existing):
        logger.info("repackaging_batch: %s already claimed by Edgar -- nothing to do", request_id)
        return
    if processed(request_id, existing):
        logger.info(
            "repackaging_batch: %s is already booked in %s -- not claiming it",
            request_id,
            CURRENCY_CREATION_TAB,
        )
        return

    sheets.append_row_raw(
        OPS_SHEET_ID,
        f"{_q(CURRENCY_CREATION_TAB)}!A:F",
        claim_row_values(request_id),
    )
    if not claimed(request_id, currency_creation_request_ids()):
        raise RuntimeError(
            f"repackaging_batch: claim row for {request_id} did not land in "
            f"{CURRENCY_CREATION_TAB} -- refusing to hand the batch on"
        )


def release(meta: IntakeMeta) -> None:
    """Hand the batch back to the Apps Script cron -- but ONLY our own open claim.

    Release is the undo of :func:`claim`, not a reset button. A row a handler already
    resolved (bare id, or a ``{id}#{n}`` per-output key) is never un-marked: that would
    re-expose a booked batch to the cron and double-post it. A batch with no claim row
    is a no-op, so release is idempotent.
    """
    request_id = parse(meta.text).request_id
    if not request_id:
        logger.warning("repackaging_batch: no Request ID to release from this row")
        return

    marker = claim_marker(request_id)
    for index, value in enumerate(_currency_creation_col_b()):
        if value != marker:
            continue
        row_number = index + 1
        sheets.batch_update(
            OPS_SHEET_ID,
            [
                {
                    "range": f"{_q(CURRENCY_CREATION_TAB)}!B{row_number}",
                    "values": [[""]],
                }
            ],
        )
        logger.info("repackaging_batch: released claim row %s for %s", row_number, request_id)
        return
    logger.info("repackaging_batch: no claim row to release for %s", request_id)


# --- registration ----------------------------------------------------------------


SPEC = register(
    FlowSpec(
        name=FLOW,
        event_tags=(EVENT_TAG,),
        spreadsheet_id=MAIN_LEDGER_ID,
        handler=None,  # KAN-302 PR 2 -- no write path yet, so this cannot look like success
        seen=seen,
        dedupe_key=dedupe_key,
        claim=claim,
        release=release,
        replaces_actions=(GAS_ACTION,),
    )
)
