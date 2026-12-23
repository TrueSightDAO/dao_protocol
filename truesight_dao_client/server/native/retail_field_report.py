"""KAN-317: native ``[RETAIL FIELD REPORT EVENT]`` handler for Edgar.

Port of the Apps Script scanner
``tokenomics/google_app_scripts/find_nearby_stores/process_retail_field_reports_telegram_logs.gs``
(scriptId 1NpHrKJW8Q4suu6-f5gXQcbjHqUZtGOG-KcIf81M1GG8lDShm5-fLphD2, webhook action
``processRetailFieldReportsFromTelegramChatLogs``).

Dedupe gate -- parity with the GAS, and the whole point of the port
-------------------------------------------------------------------
The GAS builds ``seenUpdateIds`` from **Stores Visits Field Reports** col G
(``update_id``, ``SFR_...``) on the Hit List workbook::

    var reportsValues = reportsSheet.getDataRange().getValues();
    for (var r = 1; r < reportsValues.length; r++) {
      var existingId = String(reportsValues[r][6] || '').trim();
      if (existingId) seenUpdateIds[existingId] = true;
    }

and the APPEND ITSELF is the dedupe log ("The append in step 2 also serves as the
dedup log for future runs (idempotent)"). So this is the **contributor_add family**
(KAN-314, PR #271): the gate lives on the DESTINATION tab, which means the claim must
be a ROW APPENDED THERE before the intake row lands in Telegram Chat Logs. That is
what makes the still-running Apps Script cron skip the event.

It is NOT the ``intake_status`` / col J family (KAN-315, PR #273) -- that trick only
works for a cron whose gate reads a status column of the intake row itself. Here the
gate is col G of a different workbook, so a col-J marker would not stop the cron.

A claim row is therefore: col G set, every other cell of A:N blank. That is enough for
the GAS to skip it, and it is what ``open_claims`` / ``release`` key on -- no invented
status column, no guessed marker cell.

Column layout
-------------
Resolved at runtime from the tab's own header row (row 1) by name, so only the two
positions the GAS itself hard-codes are fixed here:

* col G (index 6)  -- ``update_id`` -- the dedupe key (``reportsValues[r][6]``)
* col L (index 11) -- ``github_blob_url`` -- the blob Edgar uploaded
* col M (index 12) -- ``github_raw_url``

Rollout: the flow registers with mode ``off`` like every other ported flow, so nothing
here runs until a governor arms ``DAO_PROTOCOL_NATIVE_RETAIL_FIELD_REPORT``.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .base import FlowSpec, IntakeMeta, NativeContext, NotApplicable, register

try:  # same server-side Sheets helper the sibling native flows use
    from .. import sheets
except ImportError:  # pragma: no cover - alternate import root
    from truesight_dao_client.server import sheets

logger = logging.getLogger(__name__)

FLOW = "retail_field_report"
TAG = "[RETAIL FIELD REPORT EVENT]"
GAS_ACTION = "processRetailFieldReportsFromTelegramChatLogs"

# Telegram Chat Logs -- the canonical intake Edgar writes col G of (documented in the
# GAS header). Used as the lock granularity fallback when the Hit List id is unset.
TELEGRAM_CHAT_LOGS_ID = "1qbZZhf-_7xzmDTriaJVWj6OZshyQsFkdsAV8-pyzASQ"

# The Hit List workbook id lives in the gitignored clasp mirror (``SPREADSHEET_ID`` in
# clasp_mirrors/1NpHrKJW.../Code.js), not in the .gs file. Read it from the box env
# rather than guessing a 44-char id; an unset value fails loudly instead of writing to
# the wrong workbook.
HIT_LIST_ENV = "DAO_PROTOCOL_HIT_LIST_SPREADSHEET_ID"

REPORTS_TAB = "Stores Visits Field Reports"

DEDUP_COL = 6  # G  -- update_id (hard-coded by the GAS)
BLOB_COL = 11  # L  -- github_blob_url
RAW_COL = 12  # M   -- github_raw_url
APPEND_WIDTH = 14  # A:N -- the GAS appends one row A-N

_LINE_RE = re.compile(r"^([A-Za-z][A-Za-z0-9_\s/\-]*):\s*(.*)$")
_SIG_RE = re.compile(r"My Digital Signature:\s*([^\n\r]+)")
_BLOB_RE = re.compile(r"https://github\.com/[^/\s]+/[^/\s]+/(?:blob|tree)/[^/\s]+/\S+")


# --------------------------------------------------------------------------- helpers


def _s(value) -> str:
    return "" if value is None else str(value).strip()


def _cell(row, index: int):
    try:
        return row[index]
    except (IndexError, TypeError):
        return ""


def _q(name: str) -> str:
    return "'" + name.replace("'", "''") + "'"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _hit_list_id() -> str:
    return os.environ.get(HIT_LIST_ENV, "").strip()


# --------------------------------------------------------------------------- parsing


def parse(text: str) -> dict:
    """``parseRetailFieldReportText_`` -- label to value, body only.

    Mirrors the GAS: stop at the ``--------`` signature separator, strip the
    dao_client ``- Label: Value`` bullet, lower-case and snake-case the label.
    """
    out: dict = {}
    if not text:
        return out
    body = str(text).split("--------", 1)[0] or str(text)
    for raw in body.splitlines():
        line = (raw or "").strip()
        if not line:
            continue
        if line.startswith(TAG):
            continue
        if line.startswith("-"):
            line = line[1:].strip()
        m = _LINE_RE.match(line)
        if not m:
            continue
        out[m.group(1).strip().lower().replace(" ", "_")] = m.group(2).strip()
    return out


def signature(text: str) -> str:
    """``extractMyDigitalSignatureFromText_`` -- lives after the separator."""
    m = _SIG_RE.search(text or "")
    return m.group(1).strip() if m else ""


def blob_url(text: str, parsed: dict | None = None) -> str:
    """The GitHub blob URL of the attachment Edgar uploaded (col L)."""
    given = _s((parsed or {}).get("github_blob_url"))
    if given:
        return given
    m = _BLOB_RE.search(text or "")
    return m.group(0) if m else ""


def raw_url(blob: str) -> str:
    """Col M -- the same blob as raw.githubusercontent.com."""
    if not blob:
        return ""
    out = blob.replace("https://github.com/", "https://raw.githubusercontent.com/", 1)
    return out.replace("/blob/", "/", 1).replace("/tree/", "/", 1)


def github_path(blob: str) -> str:
    """``deriveGithubPathFromBlobUrl_`` -- repo-relative attachment path."""
    if not blob:
        return ""
    return re.sub(
        r"^https://github\.com/[^/]+/[^/]+/(?:blob|tree)/[^/]+/", "", str(blob)
    )


def dedupe_key(text: str) -> str:
    """Stable NON-PII id for the shadow log: the ``SFR_...`` Update ID."""
    return _s(parse(text).get("update_id"))


# --------------------------------------------------------------------------- tab I/O


def _reports_values() -> list:
    """Read A:N of the field-report tab; refuse rather than write blind."""
    spreadsheet_id = _hit_list_id()
    if not spreadsheet_id:
        raise NotApplicable(
            f"retail_field_report: {HIT_LIST_ENV} is not set -- the Hit List workbook "
            "id cannot be guessed"
        )
    return sheets.get_values(spreadsheet_id, f"{_q(REPORTS_TAB)}!A:N") or []


def _headers(values: list) -> dict:
    """Header name to zero-based column index, from row 1 of the tab."""
    if not values:
        return {}
    return {
        _s(h).lower().replace(" ", "_"): i
        for i, h in enumerate(values[0])
        if _s(h)
    }


def _check_layout(values: list) -> None:
    """The dedupe column the GAS hard-codes must really be the update-id column."""
    header = _s(_cell(values[0], DEDUP_COL)) if values else ""
    if "update" not in header.lower():
        raise NotApplicable(
            f"retail_field_report: {REPORTS_TAB} col G is {header!r}, not the "
            "update_id dedupe column -- refusing to write"
        )


def _rows(values: list) -> list:
    """(1-based sheet row number, row cells) for every data row."""
    return [(i + 2, row) for i, row in enumerate(values[1:])]


def _find_row(update_id: str, values: list) -> int | None:
    """1-based row of the row already carrying this update_id in col G."""
    for number, row in _rows(values):
        if _s(_cell(row, DEDUP_COL)) == update_id:
            return number
    return None


def _is_claim(row: list) -> bool:
    """A claim row has col G set and every other cell of A:N blank."""
    return all(
        not _s(_cell(row, i)) for i in range(APPEND_WIDTH) if i != DEDUP_COL
    )


def build_row(text: str, headers: dict, contributor_name: str | None = None) -> list:
    """One A:N row for the tab, filled by header name so nothing is positional.

    The GAS did this with a hard-coded 14-cell array; matching on the tab's own
    header row is the same data without a column number to drift.
    """
    parsed = parse(text)
    row = [""] * APPEND_WIDTH
    for key, value in parsed.items():
        index = headers.get(key)
        if index is None or index >= APPEND_WIDTH or index == DEDUP_COL:
            continue
        row[index] = value

    update_id = _s(parsed.get("update_id"))
    row[DEDUP_COL] = update_id

    blob = blob_url(text, parsed)
    if blob:
        row[BLOB_COL] = blob
        row[RAW_COL] = raw_url(blob)

    # The reporter, as Edgar authenticated it from the digital signature -- never
    # re-derived from the message text (KAN-311).
    if contributor_name:
        for candidate in ("reporter", "contributor", "submitter", "reported_by"):
            index = headers.get(candidate)
            if index is not None and index < APPEND_WIDTH and index != DEDUP_COL:
                row[index] = contributor_name
                break
    return row


# --------------------------------------------------------------------------- claim


def claim(meta: IntakeMeta) -> None:
    """Append the col-G marker row the Apps Script cron dedupes on, before intake."""
    update_id = _s(meta.update_id)
    if not update_id:
        raise NotApplicable("retail_field_report: no update id to claim")
    values = _reports_values()
    if not values:
        raise NotApplicable(f"retail_field_report: {REPORTS_TAB} is empty/unreadable")
    _check_layout(values)
    if _find_row(update_id, values) is not None:
        raise NotApplicable(
            f"retail_field_report: update id {update_id} is already on {REPORTS_TAB}"
        )
    row = [""] * APPEND_WIDTH
    row[DEDUP_COL] = update_id
    sheets.append_row_raw(
        _hit_list_id(), f"{_q(REPORTS_TAB)}!A:N", row
    )


def release(meta: IntakeMeta) -> None:
    """Blank OUR still-open claim so Apps Script processes the event; never a result."""
    update_id = _s(meta.update_id)
    if not update_id:
        return
    values = _reports_values()
    number = _find_row(update_id, values)
    if number is None:
        logger.info("retail_field_report: no claim to release for %s", update_id)
        return
    row = values[number - 2] if number - 2 < len(values) else []
    if not _is_claim(row):
        logger.info(
            "retail_field_report: row %s for %s already carries a report; "
            "not releasing it",
            number,
            update_id,
        )
        return
    sheets.batch_update(
        _hit_list_id(),
        [{"range": f"{_q(REPORTS_TAB)}!A{number}:N{number}", "values": [[""] * APPEND_WIDTH]}],
    )


def open_claims() -> list[str]:
    """Update ids whose col-G row is still a bare claim (handed back by the sweeper)."""
    values = _reports_values()
    return [
        _s(_cell(row, DEDUP_COL))
        for _, row in _rows(values)
        if _s(_cell(row, DEDUP_COL)) and _is_claim(row)
    ]


# --------------------------------------------------------------------------- handle


@dataclass
class Plan:
    outcome: str = ""
    update_id: str = ""
    row_number: int | None = None
    row: list = field(default_factory=list)
    reason: str = ""


def _update_id(ctx: NativeContext) -> str:
    if ctx.intake is not None and _s(ctx.intake.update_id):
        return _s(ctx.intake.update_id)
    return _s(parse(ctx.text).get("update_id"))


def handle(ctx: NativeContext) -> Plan:
    """Complete (or record) ONE ``[RETAIL FIELD REPORT EVENT]`` on the Hit List tab."""
    update_id = _update_id(ctx)
    if not update_id:
        raise NotApplicable("retail_field_report: no Update ID in the event body")
    values = _reports_values()
    _check_layout(values)
    headers = _headers(values)
    contributor = ctx.intake.contributor_name if ctx.intake is not None else None
    if contributor is None and ctx.submitter is not None:
        contributor = ctx.submitter.name
    row = build_row(ctx.text, headers, contributor)

    if ctx.dry_run:
        return Plan(
            outcome="WOULD_APPEND",
            update_id=update_id,
            row=row,
            reason=f"would write one A:N row to {REPORTS_TAB}",
        )

    if ctx.intake is None:
        raise RuntimeError(
            "retail_field_report: no intake meta -- nothing claimed to complete"
        )

    number = _find_row(update_id, values)
    if number is not None:
        sheets.batch_update(
            _hit_list_id(),
            [{"range": f"{_q(REPORTS_TAB)}!A{number}:N{number}", "values": [row]}],
        )
        return Plan(
            outcome="COMPLETED", update_id=update_id, row_number=number, row=row
        )

    # No claim row: the flow was armed without a claim, so the cron may still be
    # behind. Appending is what records the report AND closes the gate.
    sheets.append_row_raw(_hit_list_id(), f"{_q(REPORTS_TAB)}!A:N", row)
    return Plan(outcome="APPENDED", update_id=update_id, row=row)


SPEC = register(
    FlowSpec(
        name=FLOW,
        event_tags=(TAG,),
        spreadsheet_id=_hit_list_id() or TELEGRAM_CHAT_LOGS_ID,
        handler=handle,
        dedupe_key=dedupe_key,
        claim=claim,
        release=release,
        open_claims=open_claims,
        replaces_actions=(GAS_ACTION,),
    )
)
