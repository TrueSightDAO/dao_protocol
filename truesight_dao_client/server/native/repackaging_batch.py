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

Scope of this change: :func:`parse`, the dedupe predicates, :func:`claim` /
:func:`release`, and :func:`handle` -- the ``processBatchData_`` fan-out (N
``Currency Creation`` rows keyed ``{request_id}#{idx}``, then N ``Currencies`` rows).

The composition JSON publish (``putGitHubJsonAtPath_``) and the Currencies re-sort are
NOT ported yet, so write mode refuses rather than appending rows whose composition URL
would point at a file that does not exist: a half-written batch is the one state the
Apps Script cannot recover from, because ``requestIdExists_`` then skips it on every
later run. The flow stays off by default (``DAO_PROTOCOL_NATIVE_REPACKAGING_BATCH``);
nothing here is armed.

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
from .base import FlowSpec, IntakeMeta, NativeContext, register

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

# --- ledger append eligibility (Envoy review, KAN-302) ----------------------------
# The rule is READ FROM THE SHEET, never hardcoded, so a governor tightening or loosening
# a column is picked up with no code change. A target column's own Sheets data
# validation decides what may be written:
#   strict == True      Sheets REJECTS a value outside the list, so the batch is REFUSED
#                       before anything is written (GAS's setValues leaves a half-written
#                       row that retries on every run).
#   strict unset/False  Sheets only WARNS and stores the value anyway, so refusing there
#                       would DROP a batch the Apps Script would have booked: write it
#                       and log a warning.
STRICT_COLON = "column's data validation is STRICT"


@dataclass(frozen=True)
class ColumnRule:
    """One column's allowlist validation: where the list lives, and whether it is strict."""

    source_tab: str
    source_range: str
    strict: bool


@dataclass(frozen=True)
class Leg:
    """One row about to be appended to one tab."""

    spreadsheet_id: str
    tab: str
    values: list


@dataclass
class Plan:
    """What handle() would write, and why it will not."""

    request_id: str
    legs: list = field(default_factory=list)
    refused: str = ""
    errors: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    outcome: str = ""


def _col_letter(col_index: int) -> str:
    """0-based column index -> A1 letters (0 -> A, 14 -> O)."""
    letter = ""
    n = col_index + 1
    while n:
        n, rem = divmod(n - 1, 26)
        letter = chr(ord("A") + rem) + letter
    return letter


def _split_source(source: str) -> tuple[str, str]:
    """``=Entities!$A$2:$A$1745`` / ``='Contributors contact information'!$A$4:$A$1218``."""
    tab, _, rng = source.lstrip("=").partition("!")
    return tab.strip().strip("'"), rng.replace("$", "")


def _column_data_validation(spreadsheet_id: str, tab: str, col: int) -> dict | None:
    """The data-validation rule on one column of a tab, or None when it has none.

    Data validation is stored PER CELL, so this reads the column with includeGridData
    and returns the first block it finds (a governor applies the rule to the whole
    column, so the blocks are uniform). ``sheets.column_data_validation`` is used when
    the merged base provides it; the local implementation is the same read, so this
    module does not depend on another branch's helper landing first.
    """
    shared = getattr(sheets, "column_data_validation", None)
    if shared is not None:
        return shared(spreadsheet_id, tab, col)
    letter = _col_letter(col)
    resp = (
        sheets.sheets_service()
        .spreadsheets()
        .get(
            spreadsheetId=spreadsheet_id,
            ranges=[f"{sheets.quoted_prefix(tab)}!{letter}:{letter}"],
            includeGridData=True,
            fields="sheets(data(rowData(values(dataValidation))))",
        )
        .execute()
    )
    for sheet in (resp or {}).get("sheets", []):
        for data in sheet.get("data", []):
            for row in data.get("rowData", []):
                for cell in row.get("values", []):
                    dv = cell.get("dataValidation")
                    if dv:
                        return dv
    return None


def _column_rule(spreadsheet_id: str, tab: str, col: int, cache: dict) -> ColumnRule | None:
    """The allowlist rule on one target column, or None when the column has none."""
    key = ("rule", spreadsheet_id, tab, col)
    if key in cache:
        return cache[key]
    cache[key] = None
    dv = _column_data_validation(spreadsheet_id, tab, col)
    cond = (dv or {}).get("condition") or {}
    if cond.get("type") != "ONE_OF_RANGE":
        return None  # no rule, or a rule that is not an allowlist (numbers/dates/text)
    source = ((cond.get("values") or [{}])[0] or {}).get("userEnteredValue") or ""
    src_tab, src_range = _split_source(str(source))
    if src_tab and src_range:
        cache[key] = ColumnRule(src_tab, src_range, bool((dv or {}).get("strict")))
    return cache[key]


def _allowed(spreadsheet_id: str, rule: ColumnRule, cache: dict) -> set[str]:
    """The values the rule's source range allows, read once per handle() call."""
    key = ("list", spreadsheet_id, rule.source_tab, rule.source_range)
    if key not in cache:
        rows = sheets.get_values(spreadsheet_id, f"{_q(rule.source_tab)}!{rule.source_range}")
        cache[key] = {str(row[0]).strip() for row in (rows or []) if row and str(row[0]).strip()}
    return cache[key]


def check_leg(leg: Leg, cache: dict | None = None) -> tuple[str, list[str]]:
    """``(refusal, warnings)`` for one leg against its target columns' LIVE rules."""
    cache = {} if cache is None else cache
    warnings: list[str] = []
    for col, raw in enumerate(leg.values):
        value = str(raw if raw is not None else "").strip()
        if not value:
            continue  # a blank cell is not validated
        rule = _column_rule(leg.spreadsheet_id, leg.tab, col, cache)
        if rule is None or value in _allowed(leg.spreadsheet_id, rule, cache):
            continue
        detail = (
            f"{leg.tab} col {_col_letter(col)}: {value[:80]!r} is not in "
            f"{rule.source_tab}!{rule.source_range} on that spreadsheet"
        )
        if rule.strict:
            return (
                f"{detail} -- that {STRICT_COLON}, so the write would be rejected (the Apps "
                f"Script leaves a half-written row and retries every run); the whole batch "
                f"is refused before anything is written"
            ), warnings
        warnings.append(
            f"{detail} -- that column's validation is NOT strict, so Sheets stores the "
            f"value with a warning; writing it anyway"
        )
    return "", warnings


def check_legs(plan: Plan, cache: dict | None = None) -> None:
    """Refuse the plan on a STRICT mismatch; log a warning on a non-strict one."""
    cache = {} if cache is None else cache
    for leg in plan.legs:
        refusal, warnings = check_leg(leg, cache)
        for text in warnings:
            logger.warning("repackaging_batch: %s", text)
            plan.warnings.append(text)
        if refusal:
            plan.refused = refusal
            return


# --- the batch fan-out (port of processBatchData_) --------------------------------

GH_OWNER = "TrueSightDAO"
GH_REPO = "agroverse-inventory"
GH_BRANCH = "main"
CONVERSION_PROOF_NOTE = "body_stored_in_github_currency_compositions_json_only"


def _d(value) -> dict:
    """``value if it is a dict else {}`` (JS ``x && typeof x === 'object' ? x : {}``)."""
    return value if isinstance(value, dict) else {}


def _l(value) -> list:
    return value if isinstance(value, list) else []


def _fixed(value, digits: int) -> str:
    """JS ``Number(v).toFixed(d)``, or ``'?'`` when the field is absent."""
    return "?" if value is None else f"{float(value):.{digits}f}"


def sanitize_payload_for_sheets(data: dict) -> dict:
    """Port of ``sanitizePayloadForSheets_``: drop an attachment body from the row.

    A ``conversion_proof.data_base64`` blob would blow the cell limit, so GAS replaces
    the whole block with a note pointing at the composition JSON that stores it.
    """
    clone = json.loads(json.dumps(data))
    proof = _d(clone.get("conversion_proof"))
    if proof.get("data_base64"):
        clone["conversion_proof"] = {
            "filename": proof.get("filename"),
            "mime_type": proof.get("mime_type"),
            "note": CONVERSION_PROOF_NOTE,
        }
    return clone


def holder_cell(data: dict) -> str:
    """Port of GAS's ``holderCell``: label, else key, else the composition's holder."""
    holder = _d(_d(data.get("composition")).get("holder"))
    value = (
        data.get("holder_label")
        or data.get("holder_key")
        or holder.get("label")
        or holder.get("key")
        or ""
    )
    return str(value).strip()


def build_per_output_log_payload(sanitized: dict, output: dict, index: int) -> dict:
    """Port of ``buildPerOutputLogPayload_`` -- what lands in Currency Creation col F."""
    return {
        "request_id": sanitized.get("request_id"),
        "output_index": index,
        "output": output,
        "holder": {"key": sanitized.get("holder_key"), "label": sanitized.get("holder_label")},
        "totals": sanitized.get("totals") or None,
    }


def build_raw_request_text(data: dict, request_id: str, iso: str) -> str:
    """Port of ``buildRawRequestTextFromData_`` -- what lands in Currencies col N."""
    comp = _d(data.get("composition"))
    holder = (
        _d(comp.get("holder")).get("label")
        or _d(comp.get("holder")).get("key")
        or data.get("holder_label")
        or data.get("holder_key")
        or "(unset)"
    )
    inputs = _l(data.get("inputs")) or _l(comp.get("inputs"))
    outputs = _l(data.get("outputs")) or _l(comp.get("outputs"))
    totals = _d(data.get("totals")) or _d(comp.get("totals"))

    lines = [f"[{request_id}] {iso}", f"Holder: {holder}", "", "Inputs:"]
    for row in inputs:
        r = _d(row)
        tag = " [custom]" if r.get("line_kind") == "custom" else ""
        qty = "?" if r.get("quantity") is None else r.get("quantity")
        lines.append(
            f"- {r.get('currency') or '?'}{tag} ({qty} \u00d7 ${_fixed(r.get('unit_cost_usd'), 4)}"
            f" = ${_fixed(r.get('extended_cost_usd'), 4)})"
        )
    if totals.get("inputs_subtotal_usd") is not None:
        lines.append(f"Inputs total: ${_fixed(totals.get('inputs_subtotal_usd'), 4)}")
    lines += ["", "Outputs:"]
    for row in outputs:
        o = _d(row)
        display = _d(o.get("weight_display"))
        if display.get("amount") is not None:
            weight = f"{display.get('amount')} {display.get('unit')}"
        elif o.get("weight_per_unit_grams") is not None:
            weight = f"{o.get('weight_per_unit_grams')} g"
        else:
            weight = "?"
        units = "?" if o.get("units") is None else o.get("units")
        lines.append(
            f"- {o.get('suggested_currency') or '?'} ({units} \u00d7 {weight} \u2192"
            f" ${_fixed(o.get('unit_cost_usd'), 4)}/unit,"
            f" line ${_fixed(o.get('line_total_usd'), 4)})"
        )
    grams = totals.get("total_output_weight_grams")
    if grams is not None:
        grams = float(grams)
        lines.append(
            "Total finished weight: "
            + (f"{grams / 1000:.2f} kg" if grams >= 1000 else f"{grams:.1f} g")
        )
    if totals.get("cost_per_gram_usd") is not None:
        lines.append(f"Cost per gram: ${_fixed(totals.get('cost_per_gram_usd'), 6)}")
    return "\n".join(lines)


def composition_file_path(request_id: str | None) -> str:
    """Port of ``compositionFilePath_``: ``currency-compositions/{safe}.json``.

    GAS falls back to a random uuid for an unusable id; a fresh uuid would name a file
    nobody can ever find again, so the fallback here is a fixed token instead.
    """
    safe = re.sub(r"[^a-zA-Z0-9._-]", "_", str(request_id or ""))
    return f"{COMPOSITIONS_DIR}/{safe or 'unrequested'}.json"


def raw_github_file_url(repo_relative_path: str | None) -> str:
    """Port of ``rawGithubFileUrl_``."""
    path = str(repo_relative_path or "").lstrip("/")
    return f"https://raw.githubusercontent.com/{GH_OWNER}/{GH_REPO}/{GH_BRANCH}/{path}"


def _numeric(value):
    """``value`` as a number when it is one, else None (JS ``!isNaN(Number(v))``)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def currencies_row_values(output: dict, raw_request_text: str, composition_url: str) -> list:
    """One Currencies row (A..O), built the way ``appendCurrencyRowsAndSort_`` writes it.

    GAS appends ``[suggested_currency]`` and then setValue()s the unit cost, the raw
    request text and the composition URL into their configured columns; the row is
    built flat here and appended once, which is the same end state.
    """
    row = [""] * (CURRENCIES_COL_COMPOSITION_URL + 1)
    row[0] = output.get("suggested_currency")
    unit_cost = _numeric(output.get("unit_cost_usd"))
    if unit_cost is not None:
        row[CURRENCIES_COL_UNIT_COST] = unit_cost  # a number, never a string
    if raw_request_text:
        row[CURRENCIES_COL_RAW_REQUEST] = raw_request_text
    if composition_url:
        row[CURRENCIES_COL_COMPOSITION_URL] = composition_url
    return row


def build_plan(event: BatchRequest, iso: str) -> Plan:
    """Port of the ``processBatchData_`` prologue + the N-row fan-out it would write."""
    data = dict(event.payload or {})
    request_id = str(data.get("request_id") or event.request_id or "").strip()
    plan = Plan(request_id=request_id)

    outputs = _l(data.get("outputs"))
    if not outputs:
        plan.errors.append("outputs[] is required and must be non-empty")
        return plan
    for index, output in enumerate(outputs):
        if not str(_d(output).get("suggested_currency") or "").strip():
            plan.errors.append(f"outputs[{index}].suggested_currency is required")
            return plan

    sanitized = sanitize_payload_for_sheets(data)
    raw_request_text = str(data.get("raw_request_text") or "").strip() or build_raw_request_text(
        data, request_id, iso
    )
    holder = holder_cell(data)
    composition_url = raw_github_file_url(composition_file_path(request_id))

    for index, output in enumerate(outputs):
        o = _d(output)
        per_output_json = json.dumps(
            build_per_output_log_payload(sanitized, o, index), separators=(",", ":")
        )
        plan.legs.append(
            Leg(
                OPS_SHEET_ID,
                CURRENCY_CREATION_TAB,
                [
                    iso,
                    f"{request_id}#{index}",
                    o.get("suggested_currency"),
                    o.get("unit_cost_usd"),
                    holder,
                    per_output_json,
                ],
            )
        )
    for output in outputs:
        plan.legs.append(
            Leg(
                MAIN_LEDGER_ID,
                CURRENCIES_TAB,
                currencies_row_values(_d(output), raw_request_text, composition_url),
            )
        )
    return plan


def handle(ctx: NativeContext) -> Plan:
    """Port of ``processBatchData_``: compute the fan-out, write it only when certain.

    Nothing is written until every leg has passed the sheet's OWN strict validation, and
    the batch is refused WHOLE rather than half-written -- a half-written batch is the
    one thing the Apps Script cannot recover from, because ``requestIdExists_`` then
    skips the batch on every later run.
    """
    event = parse(ctx.text)
    if not event.is_batch_event:
        raise RuntimeError("repackaging_batch: no [REPACKAGING BATCH EVENT] tag in the text")
    if event.errors:
        raise RuntimeError(f"repackaging_batch: unusable row -- {'; '.join(event.errors)}")

    plan = build_plan(event, _now_iso())
    if plan.errors:
        raise RuntimeError(f"repackaging_batch: {'; '.join(plan.errors)}")
    check_legs(plan)
    if ctx.dry_run:
        plan.outcome = "DRY_RUN"
        return plan
    if plan.refused:
        raise RuntimeError(f"repackaging_batch: refusing to write -- {plan.refused}")
    raise RuntimeError(
        "repackaging_batch: the Currency Creation and Currencies rows are ported, but the "
        "composition JSON publish (putGitHubJsonAtPath_) and the Currencies re-sort are "
        "not (KAN-302 follow-up) -- refusing to append rows whose composition URL would "
        "point at a file that does not exist, which would strand the batch"
    )


SPEC = register(
    FlowSpec(
        name=FLOW,
        event_tags=(EVENT_TAG,),
        spreadsheet_id=MAIN_LEDGER_ID,
        handler=handle,  # KAN-302 PR 3 -- the fan-out; write mode still refuses
        # until the composition publish lands, so it cannot strand a batch
        seen=seen,
        dedupe_key=dedupe_key,
        claim=claim,
        release=release,
        replaces_actions=(GAS_ACTION,),
    )
)
