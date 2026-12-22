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
  ``{request_id}#`` prefix the per-output rows carry -- :func:`request_id_present`;
* then (PR 2 of KAN-302) fans the batch out: one ``Currency Creation`` row per output,
  one ``Currencies`` row per output, a composition file under
  ``currency-compositions/{request_id}.json`` and a ``currencies.json`` rebuild.

Scope of THIS change (PR 1): the module skeleton plus :func:`parse` and its tests.
``handler`` / ``claim`` / ``release`` are deliberately **not** wired -- ``handler=None``
is legal in :class:`FlowSpec` and the runner reports such a flow as ``failed``, so the
flow can never look like a success while it has no write path. The flow is off by
default (``DAO_PROTOCOL_NATIVE_REPACKAGING_BATCH``) and nothing here is armed.

``FlowSpec.spreadsheet_id`` is the Main Ledger -- the ledger of record this flow
writes ``Currencies`` rows to, and therefore the right granularity for the advisory
lock. The claim row itself lands in the ops spreadsheet (PR 2).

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

from ..sheets import base as sheets
from .base import FlowSpec, register

logger = logging.getLogger("dao_protocol.native.repackaging_batch")

FLOW = "repackaging_batch"
EVENT_TAG = "[REPACKAGING BATCH EVENT]"
GAS_ACTION = "processRepackagingBatchesFromTelegramChatLogs"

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

# Currencies (Main Ledger), 0-based. The Apps Script configures these as 1-based
# columns 2 / 14 / 15, i.e. B / N / O.
CURRENCIES_COL_UNIT_COST = 1  # B  cost_per_output_usd
CURRENCIES_COL_RAW_REQUEST = 13  # N  raw_request_text
CURRENCIES_COL_COMPOSITION_URL = 14  # O  composition JSON raw URL

COMPOSITIONS_DIR = "currency-compositions"

_REQUEST_ID_RE = re.compile(r"- Request ID:\s*(\S+)")
_PAYLOAD_RE = re.compile(r"- Batch Payload \(base64 JSON\):\s*([A-Za-z0-9+/=]+)")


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

    The Apps Script matches the bare id (a claim row) **or** the ``{id}#`` prefix the
    per-output rows are keyed with, so a half-written batch is never re-processed.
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


def _q(tab: str) -> str:
    return "'" + tab.replace("'", "''") + "'"


def currency_creation_request_ids() -> list[str]:
    """Column B of ``Currency Creation`` -- the dedupe source (GAS requestIdExists_)."""
    rows = sheets.get_values(OPS_SHEET_ID, f"{_q(CURRENCY_CREATION_TAB)}!B2:B") or []
    return [str(row[0]).strip() for row in rows if row and str(row[0]).strip()]


def seen(text: str) -> bool:
    """FlowSpec dedupe probe: the Request ID is already in ``Currency Creation``."""
    request = parse(text)
    if not request.request_id:
        return False
    return request_id_present(request.request_id, currency_creation_request_ids())


def dedupe_key(text: str) -> str:
    """Stable non-PII join key for the shadow log: the Request ID (a uuid)."""
    return parse(text).request_id or ""


# --- registration ----------------------------------------------------------------


SPEC = register(
    FlowSpec(
        name=FLOW,
        event_tags=(EVENT_TAG,),
        spreadsheet_id=MAIN_LEDGER_ID,
        handler=None,  # PR 2 of KAN-302 -- no write path yet, so this cannot look like success
        seen=seen,
        dedupe_key=dedupe_key,
        claim=None,  # PR 2: the Currency Creation claim row the cron dedupes on
        release=None,  # PR 2: blank that claim row's request_id
        replaces_actions=(GAS_ACTION,),
    )
)
