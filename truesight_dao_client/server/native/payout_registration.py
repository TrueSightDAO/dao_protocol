#!/usr/bin/env python3
"""Native port of the Apps Script `[PAYOUT REGISTRATION]` handler (KAN-286).

GAS source (tokenomics): google_app_scripts/
1MnAsIQAxcSfZO_hALOtMFJ4y1k4OnqeXKMwYs6xev600rPNUYepqcXsT/
process_payout_registration_telegram_logs.js

claim() / release() / handle() are implemented; the flow is registered with
replaces_actions=(GAS_ACTION,), so flipping it to `on` takes the submission off
the Apps Script cron. ARMING IS NOT DONE HERE: the flow only takes a native path
when the governor sets DAO_PROTOCOL_NATIVE_PAYOUT_REGISTRATION. Until then the
GAS cron runs exactly as before.

CLAIM MARKER. The GAS scanner builds `seenUpdateId` from the payout-register
tab's `telegram_update_id` column and skips any payload whose update id is
already there. So the claim is a ROW in that tab carrying the update id -- and
it is written BEFORE the intake row is appended, which is what makes the dedupe
airtight (the cron cannot see a submission whose claim does not already exist).
claim() writes a PII-free marker row; handle() rewrites that same row in place
with the canonical registration, so a completed submission still occupies
exactly one row, as it does under GAS. release() blanks the update id so the
cron picks the row up again.

A [PAYOUT REGISTRATION] payload is a planter DECLARING the PIX key to be paid
at (SS11) -- the sibling of [PAYOUT EVENT] (SS12), which is the RECEIPT of a
transfer. The two must never be conflated.

PRIVACY INVARIANTS (SS11.2 / SS11.3) -- the reason this port is careful:

* the raw PIX key goes to exactly ONE place: Event.private_row(), which feeds
  the private, governor-only `cfr program` sheet append. It is never logged,
  never put in an event payload, never committed to a public repo.
* everything else -- the shadow/parity join key, any display, any diff -- uses
  pk_hash (a public key fingerprint, SS11.1) or pix_key_masked.
* Event.__repr__ and Event.safe_dict() are the only sanctioned views of a
  parsed event; both omit the raw key.
"""

from __future__ import annotations

import re
import logging
import os
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone

from ..sheets import base as sheets
from .base import FlowSpec, IntakeMeta, NativeContext, managed_ledger_key, register

logger = logging.getLogger("dao_protocol.native.payout_registration")

FLOW = "payout_registration"
TAG = "[PAYOUT REGISTRATION]"

GAS_ACTION = "processPayoutRegistrationsFromTelegramChatLogs"
CLAIMED_BY = "Edgar native (KAN-286)"

# Intake: the ops workbook's `Telegram Chat Logs` tab (READ-ONLY natively).
OPS_SHEET_ID = "1qbZZhf-_7xzmDTriaJVWj6OZshyQsFkdsAV8-pyzASQ"
CHAT_LOGS_TAB = "Telegram Chat Logs"

# Output: the private, governor-only `cfr program` tab the GAS creates.
PAYOUT_REGISTRATIONS_TAB = "payout registrations"  # GAS PAYOUT_REG_SHEET, exact

CL_UPDATE_ID_COL = 0  # A
CL_MESSAGE_ID_COL = 3  # D
CL_MESSAGE_COL = 6  # G

# The GAS pre-write rejections, verbatim.
STATUS_REJECTED_NO_UPDATE_ID = "REJECTED_NO_TELEGRAM_UPDATE_ID"
STATUS_REJECTED_MISSING_PK_HASH = "REJECTED_MISSING_PK_HASH"

# Everything after the terminator (signature, request id, footer) is not payload.
TERMINATOR = "--------"

_FIELD_RE = re.compile(r"^([A-Za-z][A-Za-z0-9_\s/\-()]*):\s*(.*)$")
_NON_KEY_CHARS = re.compile(r"[^a-z0-9]+")
_UUID_PREFIX_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}", re.IGNORECASE)
_PENDING_RE = re.compile(r"\(pending governor assignment\)", re.IGNORECASE)
_NA_RE = re.compile(r"n/a", re.IGNORECASE)

# Canonical label -> field name. Labels are normalised first, so
# "Planting Identity (pk_hash)" arrives here as "planting_identity_pk_hash".
_KEY_ALIASES = {
    "pk_hash": "pk_hash",
    "planting_identity": "pk_hash",
    "planting_identity_pk_hash": "pk_hash",
    "program": "program_slug",
    "program_name": "program_slug",
    "program_slug": "program_slug",
    "pix_key": "pix_key",
    "pix_key_type": "pix_key_type",
    "pix_key_masked": "pix_key_masked",
    "masked_pix_key": "pix_key_masked",
    "submission_source": "submission_source",
}


def normalize_key(label: str) -> str:
    """`PIX Key Type` -> `pix_key_type` (mirrors payoutRegNormKey_)."""
    return _NON_KEY_CHARS.sub("_", str(label or "").strip().lower()).strip("_")


def clean_value(value: object) -> str:
    """The GAS payoutRegCleanValue_: both placeholder spellings mean empty."""
    text = str(value if value is not None else "").strip()
    if not text:
        return ""
    if _PENDING_RE.fullmatch(text) or _NA_RE.fullmatch(text):
        return ""
    return text


def is_registration(text: str) -> bool:
    """True only when the tag is the FIRST non-empty line.

    A submission that merely MENTIONS the tag in its description is not a
    registration (mirrors isPayoutRegistrationEvent_).
    """
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        return line.startswith(TAG)
    return False


def parse_fields(text: str) -> dict:
    """Parse `- Field: value` lines, exactly as the GAS parser does.

    * the tag line and blank lines are skipped;
    * a line that is exactly the terminator stops accumulation, so the trailing
      signature / request-transaction-id prose cannot fold into the last field;
    * a non-field line continues the previous field.
    """
    fields = {}
    last_key = None
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith(TAG):
            continue
        if line == TERMINATOR:
            last_key = None
            continue
        is_field = line.startswith("-")
        probe = line[1:].strip() if is_field else line
        match = _FIELD_RE.match(probe)
        if is_field and match:
            normalized = normalize_key(match.group(1))
            key = _KEY_ALIASES.get(normalized, normalized)
            fields[key] = match.group(2).strip()
            last_key = key
        elif last_key is not None:
            existing = fields.get(last_key, "")
            fields[last_key] = (existing + " " + line).strip() if existing else line
    return fields


def mask_key(key: str, key_type: str = "") -> str:
    """Derive a display-safe mask from a raw key. NEVER returns the raw value.

    Faithful to the GAS payoutRegMaskKey_, including branch order:

        CPF   111.444.777-35       -> ***.***.***-35
        CNPJ  11.222.333/0001-99   -> **.***.***/****-99
        email a@example.com        -> a***@example.com
        phone +55 11 99999-8888    -> *****8888
        EVP   <uuid>               -> ****...last4
        other                      -> ****last4 (or **** when too short)
    """
    value = str(key if key is not None else "").strip()
    if not value:
        return ""
    kind = str(key_type or "").strip().upper()
    digits = re.sub(r"\D", "", value)
    if kind == "CPF" or len(digits) == 11:
        return "***.***.***-" + digits[-2:]
    if kind == "CNPJ" or len(digits) == 14:
        return "**.***.***/****-" + digits[-2:]
    if kind == "EMAIL" or "@" in value:
        return value[0] + "***" + value[value.index("@") :]
    if kind == "PHONE" or (value[0] == "+" and len(digits) >= 10):
        return "*****" + digits[-4:]
    if kind == "EVP" or _UUID_PREFIX_RE.match(value):
        return "****..." + value[-4:]
    return ("****" + value[-4:]) if len(value) > 4 else "****"


@dataclass(frozen=True)
class Event:
    """One parsed `[PAYOUT REGISTRATION]` payload.

    pix_key is RAW and is the single secret field here: it carries repr=False
    so it cannot slip into a traceback or a log line, and it is absent from
    safe_dict(). private_row() is the one sanctioned reader.
    """

    telegram_update_id: str = ""
    telegram_message_id: str = ""
    pk_hash: str = ""
    program_slug: str = ""
    pix_key_type: str = ""
    pix_key: str = field(default="", repr=False)
    pix_key_masked: str = ""
    submission_source: str = ""

    def safe_dict(self) -> dict:
        """The loggable / joinable view of the event. Never contains the key."""
        return {
            "telegram_update_id": self.telegram_update_id,
            "telegram_message_id": self.telegram_message_id,
            "pk_hash": self.pk_hash,
            "program_slug": self.program_slug,
            "pix_key_type": self.pix_key_type,
            "pix_key_masked": self.pix_key_masked,
            "submission_source": self.submission_source,
        }

    def private_row(self) -> dict:
        """The ONLY sanctioned consumer of the raw key: the private-sheet append.

        Feeds the private, governor-only `cfr program` tab (SS11.2). Never pass
        the result to a log, an event payload, or a public repo.
        """
        row = self.safe_dict()
        row["pix_key"] = self.pix_key
        return row


def parse(text: str) -> Event:
    """Parse one signed payload into an Event."""
    fields = parse_fields(text)
    pix_type = clean_value(fields.get("pix_key_type", ""))
    pix_key = clean_value(fields.get("pix_key", ""))
    declared_mask = clean_value(fields.get("pix_key_masked", ""))
    return Event(
        pk_hash=clean_value(fields.get("pk_hash", "")),
        program_slug=clean_value(fields.get("program_slug", "")),
        pix_key_type=pix_type,
        pix_key=pix_key,
        pix_key_masked=declared_mask or mask_key(pix_key, pix_type),
        submission_source=clean_value(fields.get("submission_source", "")),
    )


def rejection_reason(event: Event, *, telegram_update_id: str = "") -> str:
    """The GAS pre-write validation, in GAS's own order. "" means accepted.

    Verbatim order: an intake row with no Update ID is rejected first, then a
    payload with no pk_hash -- because the public key IS the identity (SS11.1),
    so without it there is nothing to pay.
    """
    update_id = (telegram_update_id or event.telegram_update_id).strip()
    if not update_id:
        return STATUS_REJECTED_NO_UPDATE_ID
    if not event.pk_hash:
        return STATUS_REJECTED_MISSING_PK_HASH
    return ""


def dedupe_key(text: str) -> str:
    """Stable NON-PII join key for the shadow/parity log: the planter's pk_hash.

    pk_hash is a PUBLIC key fingerprint (SS11.1) and is what the GAS upsert keys
    on, so a shadowed plan joins the row Apps Script actually wrote. The raw PIX
    key must never be used here -- the shadow log masks its key, and a masked key
    cannot be joined, so parity would report the entry unparifiable rather than
    leaking the value.
    """
    return parse(text).pk_hash


# --- payout register tab: claim / write / release -----------------------------

STATUS_ACTIVE = "ACTIVE"
STATUS_SUPERSEDED = "SUPERSEDED"
STATUS_NATIVE_CLAIMED = "NATIVE_CLAIMED"
STATUS_NATIVE_RELEASED = "NATIVE_RELEASED"

RELEASED_BY = "Edgar native (KAN-286) - released to Apps Script"
RECORDED_BY = "Edgar native (KAN-286)"

# The private, governor-only workbook. Read from the environment -- never
# hard-coded, because a wrong id would silently publish planter PIX keys to a
# workbook nobody vetted (SS11.2).
PRIVATE_SHEET_ENV = "CFR_PROGRAM_SPREADSHEET_ID"

# Column names are resolved from the LIVE header row, never by position: the GAS
# writes by header name too, so a reordered tab must not shift a PIX key into
# the wrong column.
COL_UPDATE_ID = "telegram_update_id"
COL_MESSAGE_ID = "telegram_message_id"
COL_PK_HASH = "pk_hash"
COL_STATUS = "status"
COL_ERROR = "error_message"
COL_CREATED = "created_at_utc"
COL_SUPERSEDES = "supersedes_row"


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _q(tab: str) -> str:
    return "'" + str(tab).replace("'", "''") + "'"


def _col_letter(index: int) -> str:
    letters = ""
    n = int(index)
    while n >= 0:
        letters = chr(ord("A") + n % 26) + letters
        n = n // 26 - 1
    return letters


def _private_sheet_id() -> str:
    """The governor-only `cfr program` workbook id, or a loud failure."""
    sheet_id = os.environ.get(PRIVATE_SHEET_ENV, "").strip()
    if not sheet_id:
        raise RuntimeError(
            f"payout_registration: {PRIVATE_SHEET_ENV} is not set. The payout "
            "register holds raw planter PIX keys (SS11.2) and lives in a "
            "governor-only workbook, so the id is never defaulted or guessed."
        )
    return sheet_id


def _key_for(sheet_id: str) -> str | None:
    """The private workbook is shared with the ledger-manager SA only (KAN-286)."""
    if sheet_id == os.environ.get(PRIVATE_SHEET_ENV, "").strip():
        return managed_ledger_key()
    return None


def _table(sheet_id: str, tab: str) -> tuple[list[str], list[list[str]]]:
    """(headers, data rows) for a tab. Rows are returned verbatim."""
    rows = sheets.get_values(sheet_id, f"{_q(tab)}!A1:ZZ", key_path=_key_for(sheet_id)) or []
    if not rows:
        return [], []
    headers = [str(c or "").strip() for c in rows[0]]
    return headers, [list(r) for r in rows[1:]]


def _index(headers: list[str], name: str) -> int:
    want = str(name).strip().lower()
    for i, head in enumerate(headers):
        if str(head).strip().lower() == want:
            return i
    return -1


def _row_by_name(headers: list[str], mapping: dict) -> list[str]:
    """A full-width row with each named column filled from ``mapping``."""
    row = [""] * len(headers)
    for name, value in mapping.items():
        i = _index(headers, name)
        if 0 <= i < len(row):
            row[i] = value
    return row


def _find_row(headers: list[str], rows: list[list[str]], update_id: str) -> int | None:
    """1-based sheet row whose telegram_update_id is ``update_id`` (newest wins)."""
    idx = _index(headers, COL_UPDATE_ID)
    if idx < 0:
        return None
    for offset in range(len(rows) - 1, -1, -1):
        row = rows[offset]
        if idx < len(row) and str(row[idx]).strip() == str(update_id).strip():
            return offset + 2  # +1 header, +1 for 1-based
    return None


def _require_update_id_column(headers: list[str]) -> int:
    """The claim IS the update id; without the column there is no claim."""
    idx = _index(headers, COL_UPDATE_ID)
    if idx < 0:
        raise RuntimeError(
            "payout_registration: the payout register has no "
            f"'{COL_UPDATE_ID}' header, so a claim cannot be recorded and the "
            "Apps Script cron would re-process the submission."
        )
    return idx


def claim(meta: IntakeMeta) -> None:
    """Publish the cron's dedupe marker BEFORE the intake row exists.

    The marker is PII-free on purpose: it carries the update id, a timestamp and
    a status -- never the payload text, never a key.
    """
    sheet_id = _private_sheet_id()
    headers, _rows = _table(sheet_id, PAYOUT_REGISTRATIONS_TAB)
    _require_update_id_column(headers)
    row = _row_by_name(
        headers,
        {
            COL_CREATED: _now_iso(),
            COL_UPDATE_ID: meta.update_id,
            COL_STATUS: STATUS_NATIVE_CLAIMED,
            COL_ERROR: CLAIMED_BY,
        },
    )
    sheets.append_row_raw(
        sheet_id,
        f"{_q(PAYOUT_REGISTRATIONS_TAB)}!A:{_col_letter(max(len(row) - 1, 0))}",
        row,
        key_path=_key_for(sheet_id),
    )


def release(meta: IntakeMeta) -> None:
    """Blank the claim's update id so the Apps Script cron processes the row."""
    sheet_id = _private_sheet_id()
    headers, rows = _table(sheet_id, PAYOUT_REGISTRATIONS_TAB)
    idx_update = _require_update_id_column(headers)
    sheet_row = _find_row(headers, rows, meta.update_id)
    if sheet_row is None:
        logger.warning("payout_registration: no claim row to release for %s", meta.update_id)
        return
    data = [
        {
            "range": f"{_q(PAYOUT_REGISTRATIONS_TAB)}!{_col_letter(idx_update)}{sheet_row}",
            "values": [[""]],
        }
    ]
    idx_pk = _index(headers, COL_PK_HASH)
    if idx_pk >= 0:
        data.append(
            {
                "range": f"{_q(PAYOUT_REGISTRATIONS_TAB)}!{_col_letter(idx_pk)}{sheet_row}",
                "values": [[""]],
            }
        )
    idx_status = _index(headers, COL_STATUS)
    if idx_status >= 0:
        data.append(
            {
                "range": f"{_q(PAYOUT_REGISTRATIONS_TAB)}!{_col_letter(idx_status)}{sheet_row}",
                "values": [[STATUS_NATIVE_RELEASED]],
            }
        )
    idx_error = _index(headers, COL_ERROR)
    if idx_error >= 0:
        data.append(
            {
                "range": f"{_q(PAYOUT_REGISTRATIONS_TAB)}!{_col_letter(idx_error)}{sheet_row}",
                "values": [[RELEASED_BY]],
            }
        )
    sheets.batch_update(sheet_id, data, key_path=_key_for(sheet_id))


def _supersedable(headers: list[str], row: list[str], pk_hash: str) -> bool:
    """Mirrors supersedePriorPayoutRows_: same pk_hash, not already terminal."""
    idx_pk = _index(headers, COL_PK_HASH)
    if idx_pk < 0 or idx_pk >= len(row):
        return False
    if str(row[idx_pk]).strip() != pk_hash or not pk_hash:
        return False
    idx_status = _index(headers, COL_STATUS)
    status = str(row[idx_status]).strip().upper() if 0 <= idx_status < len(row) else ""
    if status in (STATUS_SUPERSEDED, STATUS_NATIVE_CLAIMED, STATUS_NATIVE_RELEASED):
        return False
    return not status.startswith("REJECTED")


@dataclass
class Plan:
    """What handle() will write (and, in `on` mode, did write).

    ``description`` is the only free-text field that leaves the handler, so it
    is built from pk_hash + the MASK -- never from the raw key.
    """

    outcome: str = ""
    description: str = ""
    pk_hash: str = ""
    rejection: str = ""
    error_message: str = ""
    supersedes_row: str = ""
    superseded: list = field(default_factory=list)
    refused: list = field(default_factory=list)


def build_plan(event: Event) -> Plan:
    """Decide, without writing, what this submission becomes."""
    plan = Plan(pk_hash=event.pk_hash)
    plan.description = " ".join(
        part
        for part in (
            TAG,
            event.pk_hash or "(no pk_hash)",
            event.pix_key_masked or "(no key)",
            event.program_slug,
        )
        if part
    )
    reason = rejection_reason(event, telegram_update_id=event.telegram_update_id)
    if reason:
        plan.outcome = "rejected"
        plan.rejection = reason
        plan.error_message = (
            "No pk_hash in the [PAYOUT REGISTRATION] payload; nothing to link the PIX key to."
            if reason == STATUS_REJECTED_MISSING_PK_HASH
            else "Telegram Chat Logs row has no Update ID column A"
        )
        return plan
    plan.outcome = "recorded"
    return plan


def _write_register_row(
    sheet_id: str,
    headers: list[str],
    target_row: int | None,
    mapping: dict,
) -> None:
    """Rewrite the claim row in place, or append when there is no claim row."""
    row = _row_by_name(headers, mapping)
    if target_row is None:
        sheets.append_row_raw(
            sheet_id,
            f"{_q(PAYOUT_REGISTRATIONS_TAB)}!A:{_col_letter(max(len(row) - 1, 0))}",
            row,
            key_path=_key_for(sheet_id),
        )
        return
    last = _col_letter(max(len(headers) - 1, 0))
    sheets.batch_update(
        sheet_id,
        [
            {
                "range": f"{_q(PAYOUT_REGISTRATIONS_TAB)}!A{target_row}:{last}{target_row}",
                "values": [row],
            }
        ],
        key_path=_key_for(sheet_id),
    )


def _mirror(headers: list[str], mapping: dict) -> None:
    """Best-effort mirror on the (ACL-private) intake workbook -- an UPSERT, as in GAS.

    ``appendPayoutRegistrationMirrorRow_`` calls the same ``upsertPayoutRegistrationRow_``
    as the private tab, so the mirror also ends with exactly ONE ``ACTIVE`` row per
    pk_hash: earlier payable rows are flipped to ``SUPERSEDED`` before the new row is
    appended. A plain append would leave two ACTIVE keys for one planter on the sheet
    an operator pays from.

    SS11.3-bis: a mirror failure must NEVER block the canonical private write, and --
    because a Sheets API error can echo the offending cell value -- the failure is
    logged by exception TYPE only, so a raw PIX key cannot reach a log line.
    """
    try:
        m_headers, m_rows = _table(OPS_SHEET_ID, PAYOUT_REGISTRATIONS_TAB)
        m_headers = m_headers or headers
        pk_hash = str(mapping.get(COL_PK_HASH) or "")
        idx_status = _index(m_headers, COL_STATUS)
        prior = [
            offset + 2
            for offset, row in enumerate(m_rows)
            if _supersedable(m_headers, row, pk_hash)
        ]
        if prior and idx_status >= 0:
            sheets.batch_update(
                OPS_SHEET_ID,
                [
                    {
                        "range": f"{_q(PAYOUT_REGISTRATIONS_TAB)}!{_col_letter(idx_status)}{row}",
                        "values": [[STATUS_SUPERSEDED]],
                    }
                    for row in prior
                ],
            )
        mirrored = dict(mapping)
        mirrored[COL_SUPERSEDES] = str(max(prior)) if prior else ""
        sheets.append_row_raw(
            OPS_SHEET_ID,
            f"{_q(PAYOUT_REGISTRATIONS_TAB)}!A:{_col_letter(max(len(m_headers) - 1, 0))}",
            _row_by_name(m_headers, mirrored),
        )
    except Exception as exc:  # noqa: BLE001 - a mirror must never block the write
        logger.warning("payout_registration: mirror write failed (%s)", type(exc).__name__)


def handle(ctx: NativeContext) -> Plan:
    """Write the registration the Apps Script cron would have written."""
    event = parse(ctx.text)
    if ctx.intake is not None:
        event = replace(
            event,
            telegram_update_id=ctx.intake.update_id,
            telegram_message_id=ctx.intake.message_id,
        )
    plan = build_plan(event)
    if ctx.dry_run:
        # Shadow mode: the plan is the evidence; nothing (least of all a raw key) is written.
        return plan

    sheet_id = _private_sheet_id()
    headers, rows = _table(sheet_id, PAYOUT_REGISTRATIONS_TAB)
    _require_update_id_column(headers)
    target_row = _find_row(headers, rows, event.telegram_update_id)

    if plan.rejection:
        _write_register_row(
            sheet_id,
            headers,
            target_row,
            {
                COL_CREATED: _now_iso(),
                COL_UPDATE_ID: event.telegram_update_id,
                COL_MESSAGE_ID: event.telegram_message_id,
                COL_PK_HASH: event.pk_hash,
                COL_STATUS: plan.rejection,
                COL_ERROR: plan.error_message,
            },
        )
        return plan

    prior = [
        offset + 2 for offset, row in enumerate(rows) if _supersedable(headers, row, event.pk_hash)
    ]
    plan.superseded = prior
    plan.supersedes_row = str(max(prior)) if prior else ""
    if prior:
        plan.outcome = "updated"

    mapping = dict(event.private_row())
    mapping.update(
        {
            COL_CREATED: _now_iso(),
            COL_UPDATE_ID: event.telegram_update_id,
            COL_MESSAGE_ID: event.telegram_message_id,
            COL_STATUS: STATUS_ACTIVE,
            COL_SUPERSEDES: plan.supersedes_row,
            COL_ERROR: "",  # GAS leaves error_message blank on an ACTIVE row
        }
    )
    _write_register_row(sheet_id, headers, target_row, mapping)

    idx_status = _index(headers, COL_STATUS)
    if prior and idx_status >= 0:
        sheets.batch_update(
            sheet_id,
            [
                {
                    "range": f"{_q(PAYOUT_REGISTRATIONS_TAB)}!{_col_letter(idx_status)}{row}",
                    "values": [[STATUS_SUPERSEDED]],
                }
                for row in prior
            ],
            key_path=_key_for(sheet_id),
        )

    _mirror(headers, mapping)
    return plan


# Registered so the package invariant holds, and complete enough that flipping
# the flow to `on` suppresses the Apps Script cron it replaces. THE ARMING GATE
# IS NOT TOUCHED HERE -- with DAO_PROTOCOL_NATIVE_PAYOUT_REGISTRATION unset the
# cron keeps doing the work exactly as it does today.
SPEC = register(
    FlowSpec(
        name=FLOW,
        event_tags=(TAG,),
        spreadsheet_id=OPS_SHEET_ID,
        handler=handle,
        dedupe_key=dedupe_key,
        claim=claim,
        release=release,
        replaces_actions=(GAS_ACTION,),
    )
)
