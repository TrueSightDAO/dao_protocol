#!/usr/bin/env python3
"""[KAN-318] [PROGRAM REGISTRATION REQUEST] native port.

Python port of ``processProgramRegistrationsFromTelegramChatLogs`` in tokenomics
``google_app_scripts/agroverse_qr_codes/process_program_registration_telegram_logs.gs``
(live project 1MnAsIQAxcSfZO_hALOtMFJ4y1k4OnqeXKMwYs6xev600rPNUYepqcXsT; the other
project id in that file's header is the DEPRECATED 1slQVojn... predecessor), for the
one submission Edgar just received.

The public self-serve form (truesight.me/lineage-register.html -> lineage-register.js)
submits a signed ``[PROGRAM REGISTRATION REQUEST]`` to Edgar, which writes the payload
into Telegram Chat Logs col G and webhooks the scanner. This module does that scanner's
job for the one event. NO provisioning happens here -- subdomain, ledger, currency and
SA access are governor-gated in a separate approval flow, and the DApp reads the PENDING
rows via ``getPendingProgramRegistrations`` (which stays on Apps Script).

What Apps Script does for one event
===================================
1. ``isProgramRegistrationEvent_``: the tag must be the FIRST non-empty line. Edgar
   routes by substring, so a contribution that merely MENTIONS the tag in its
   description is not an event -- those are skipped.
2. The Telegram Update ID (Telegram Chat Logs col A) is the only dedupe key: a row
   already on ``Program Registrations`` col B is skipped. No Update ID -> a
   ``REJECTED_NO_TELEGRAM_UPDATE_ID`` row keyed ``NO_UPDATE_ID_ROW_<row>``.
3. ``parseProgramRegistrationEventText_``: ``- Field: value`` lines become keys
   (lower-cased, whitespace -> underscore); a line that is not a field continues the
   previous value, so a multi-line Description survives. The body stops at the first
   ``--------`` separator and the leading tag line is ignored.
4. ``programRegCleanValue_``: the form's ``(pending governor assignment)`` and ``n/a``
   placeholders are stored as empty.
5. No Display Name -> ``REJECTED_MISSING_NAME``.
6. Otherwise a ``PENDING`` row lands on ``Program Registrations`` for a governor.

Cron coexistence -- the claim
=============================
:func:`claim` appends the ``Program Registrations`` row with Status ``EDGAR CLAIMED``
before the intake row exists, so the hourly Apps Script safety-net cron sees the update
id on col B and skips the event. :func:`handle` fills that row in one write;
:func:`release` blanks it while it still says CLAIMED, handing the event back to Apps
Script unchanged.

Deliberate differences from Apps Script
=======================================
* No ``ensureProgramRegistrationsSheet_``: a missing tab is an error, never a silently
  created one (same rule as contributor_add).
* A value Sheets would read as a formula is written as text.
* The per-row ``try/catch`` that records Status ``error`` is not reproduced: a failure
  raises, so the claim is released and Apps Script (the backstop) records that ``error``
  row itself. Nothing is silently swallowed.
* A message with no Update ID raises :class:`NotApplicable` in :func:`claim` instead of
  writing ``NO_UPDATE_ID_ROW_<row>``: that subkey is the Telegram Chat Logs row number,
  which the native context does not carry, and Apps Script still writes it.
* ``ensureProgramRegHourlyTriggerInstalled_`` and ``getPendingProgramRegistrations``
  stay on Apps Script.
* Like Apps Script there is NO authority check: this handler only collects requests into
  a reviewable surface, and the payload's ``origin_identity`` is the requester's own
  typed claim about themselves. The verified signer is ``ctx.submitter``.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone

from ..sheets import base as sheets
from .base import FlowSpec, IntakeMeta, NativeContext, NotApplicable, register

logger = logging.getLogger("dao_protocol.native.program_registration")

FLOW = "program_registration"
TAG = "[PROGRAM REGISTRATION REQUEST]"
GAS_ACTION = "processProgramRegistrationsFromTelegramChatLogs"

# Canonical Telegram intake workbook; "Program Registrations" is a sibling tab.
TELEGRAM_SPREADSHEET_ID = "1qbZZhf-_7xzmDTriaJVWj6OZshyQsFkdsAV8-pyzASQ"
PR_TAB = "Program Registrations"

# "Program Registrations" columns A:S (PROGRAM_REG_HEADERS).
PR_HEADERS = (
    "created_at_utc",
    "telegram_update_id",
    "telegram_message_id",
    "status",
    "program_slug",
    "display_name",
    "description",
    "capabilities",
    "partner_organization",
    "website",
    "logo_url",
    "roster_sheet_url",
    "admin_subdomain",
    "currency",
    "ledger_codename",
    "price",
    "origin_identity",
    "submission_source",
    "error_message",
)
DEDUP_WIDTH = 19
D_UPDATE_ID = 1
D_STATUS = 3

CLAIMED = "EDGAR CLAIMED"
PENDING = "PENDING"
REJECTED_MISSING_NAME = "REJECTED_MISSING_NAME"
# Apps Script writes "error" for a row that raised; see the module docstring for why the
# native port lets that raise instead.
ERROR = "error"

MISSING_NAME_MESSAGE = "No Display Name in the [PROGRAM REGISTRATION REQUEST] payload."
SEPARATOR = "--------"

# The payload fields carried into the row, in header order.
FIELD_KEYS = (
    "program_slug",
    "display_name",
    "description",
    "capabilities",
    "partner_organization",
    "website",
    "logo_url",
    "roster_sheet_url",
    "admin_subdomain",
    "currency",
    "ledger_codename",
    "price",
    "origin_identity",
    "submission_source",
)

_FIELD_RE = re.compile(r"^([A-Za-z][A-Za-z0-9_\s/\-]*):\s*(.*)$")
_PLACEHOLDER_RE = re.compile(r"^\(pending governor assignment\)$|^n/a$", re.IGNORECASE)


def _q(tab: str) -> str:
    return sheets.quoted_prefix(tab)


def _cell(row: list, idx: int) -> object:
    return row[idx] if 0 <= idx < len(row) and row[idx] is not None else ""


def _s(value: object) -> str:
    return str(value if value is not None else "").strip()


def _text(value: object) -> object:
    """A string Sheets would read as a formula is written as text."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@"):
        return "'" + value
    return value


def _now() -> str:
    """``new Date().toISOString()``."""
    moment = datetime.now(timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def _clean(value: object) -> str:
    """``programRegCleanValue_``: the form's placeholders are stored as empty."""
    text = _s(value)
    if not text:
        return ""
    if _PLACEHOLDER_RE.match(text):
        return ""
    return text


# --------------------------------------------------------------------------- parsing


def is_program_registration_event(message: str) -> bool:
    """``isProgramRegistrationEvent_``: the tag must be the FIRST non-empty line.

    Edgar routes by substring, so a contribution that merely mentions the tag in its
    description must not be treated as a registration request.
    """
    for raw_line in re.split(r"\r?\n", str(message or "")):
        line = raw_line.strip()
        if not line:
            continue
        return line.startswith(TAG)
    return False


def parse_fields(text: str) -> dict:
    """``parseProgramRegistrationEventText_``, message for message.

    The body stops at the first ``--------`` separator. ``- Field: value`` lines become
    keys (lower-cased, whitespace -> underscore); any other line continues the previous
    value, which is how a multi-line Description survives. The tag line is ignored.
    """
    result: dict[str, str] = {}
    body = str(text or "").split(SEPARATOR, 1)[0]
    if not body:
        body = str(text or "")
    last_key = None
    for raw_line in re.split(r"\r?\n", body):
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith(TAG):
            continue
        is_field = line[:1] == "-"
        probe = line[1:].strip() if is_field else line
        match = _FIELD_RE.match(probe)
        if match and is_field:
            key = re.sub(r"\s+", "_", match.group(1).strip().lower())
            result[key] = match.group(2).strip()
            last_key = key
        elif last_key:
            previous = result[last_key]
            result[last_key] = (previous + " " if previous else "") + line
    return result


@dataclass(frozen=True)
class Parsed:
    fields: dict
    display_name: str


def parse(text: str) -> Parsed:
    """The payload with every placeholder normalised to empty."""
    raw = parse_fields(text)
    return Parsed(
        fields={key: _clean(raw.get(key)) for key in FIELD_KEYS},
        display_name=_clean(raw.get("display_name")),
    )


# ----------------------------------------------------------------------- sheet reads


def _rows() -> list:
    return sheets.get_values(TELEGRAM_SPREADSHEET_ID, f"{_q(PR_TAB)}!A2:S") or []


def _claimed_row(update_id: str) -> int | None:
    """Sheet row of OUR claim for ``update_id`` (the last one, if ever two)."""
    rows = _rows()
    for i in range(len(rows) - 1, -1, -1):
        row = rows[i]
        if _s(_cell(row, D_UPDATE_ID)) == update_id and _s(_cell(row, D_STATUS)) == CLAIMED:
            return i + 2
    return None


def registration_row(
    update_id: str,
    message_id: str,
    parsed: Parsed,
    status: str,
    error_message: str,
    created_at: str,
) -> list:
    """``appendProgramRegistrationRow_``, in header order (A:S)."""
    fields = parsed.fields
    return [
        created_at,
        _s(update_id),
        _s(message_id),
        status,
        _text(fields.get("program_slug", "")),
        _text(parsed.display_name),
        _text(fields.get("description", "")),
        _text(fields.get("capabilities", "")),
        _text(fields.get("partner_organization", "")),
        _text(fields.get("website", "")),
        _text(fields.get("logo_url", "")),
        _text(fields.get("roster_sheet_url", "")),
        _text(fields.get("admin_subdomain", "")),
        _text(fields.get("currency", "")),
        _text(fields.get("ledger_codename", "")),
        _text(fields.get("price", "")),
        _text(fields.get("origin_identity", "")),
        _text(fields.get("submission_source", "")),
        _text(error_message),
    ]


# ------------------------------------------------------------------ claim / release


def claim(meta: IntakeMeta) -> None:
    """Append the ``Program Registrations`` row Apps Script dedupes on, before intake."""
    update_id = _s(meta.update_id)
    if not update_id:
        raise NotApplicable("no update id to claim")
    if any(_s(_cell(r, D_UPDATE_ID)) == update_id for r in _rows()):
        raise NotApplicable(f"update id {update_id} is already on {PR_TAB}")
    # TODO(KAN-318): the Telegram message id lives in Telegram Chat Logs col D, which the
    # claim does not have yet; :func:`handle` fills it from ctx.intake when it carries it.
    row = registration_row(update_id, "", Parsed(fields={}, display_name=""), CLAIMED, "", _now())
    sheets.append_row_raw(TELEGRAM_SPREADSHEET_ID, f"{_q(PR_TAB)}!A:S", row)


def release(meta: IntakeMeta) -> None:
    """Blank OUR still-open claim so Apps Script processes the event; never a result."""
    row = _claimed_row(_s(meta.update_id))
    if row is None:
        logger.info("program_registration: no open claim to release for %s", meta.update_id)
        return
    sheets.batch_update(
        TELEGRAM_SPREADSHEET_ID,
        [{"range": f"{_q(PR_TAB)}!A{row}:S{row}", "values": [[""] * DEDUP_WIDTH]}],
    )


def open_claims() -> list[str]:
    """KAN-312: update ids still carrying the claim marker."""
    return [
        _s(_cell(r, D_UPDATE_ID))
        for r in _rows()
        if _s(_cell(r, D_STATUS)) == CLAIMED and _s(_cell(r, D_UPDATE_ID))
    ]


# --------------------------------------------------------------------------- handle


@dataclass(frozen=True)
class Plan:
    status: str
    error_message: str = ""


def plan_for(parsed: Parsed) -> Plan:
    """The disposition Apps Script would record for a parsed payload."""
    if not parsed.display_name:
        return Plan(status=REJECTED_MISSING_NAME, error_message=MISSING_NAME_MESSAGE)
    return Plan(status=PENDING)


def submitter_label(ctx: NativeContext) -> str:
    """The VERIFIED signer, for the log line only.

    The payload's own ``origin_identity`` is the requester's typed claim about itself and
    is never authority -- and, like Apps Script, this handler makes no authority decision
    at all (the form is public self-serve; provisioning stays governor-gated downstream).
    TODO(KAN-318): if the review surface ever carries verified provenance, ctx.submitter
    is the trustworthy source, not origin_identity.
    """
    submitter = getattr(ctx, "submitter", None)
    return _s(getattr(submitter, "email", None) or submitter)


def handle(ctx: NativeContext) -> Plan:
    """File one program registration request on the governor review surface."""
    if not is_program_registration_event(ctx.text):
        raise NotApplicable("first non-empty line is not the [PROGRAM REGISTRATION REQUEST] tag")
    parsed = parse(ctx.text)
    if ctx.dry_run:
        return plan_for(parsed)
    if ctx.intake is None:
        raise RuntimeError("program_registration: no intake meta -- nothing claimed to complete")
    update_id = _s(ctx.intake.update_id)
    if not update_id:
        raise RuntimeError("program_registration: intake row has no Telegram update id")
    audit_row = _claimed_row(update_id)
    if audit_row is None:
        raise RuntimeError(f"program_registration: claimed row for {update_id} is gone")
    # The message id is intake metadata (Telegram Chat Logs col D): taken from the intake
    # row when it carries one, stored blank otherwise -- never guessed.
    message_id = _s(getattr(ctx.intake, "message_id", ""))
    plan = plan_for(parsed)
    logger.info(
        "program_registration: filing %s for update %s (verified submitter: %s)",
        plan.status,
        update_id,
        submitter_label(ctx),
    )
    sheets.batch_update(
        TELEGRAM_SPREADSHEET_ID,
        [
            {
                "range": f"{_q(PR_TAB)}!A{audit_row}:S{audit_row}",
                "values": [
                    registration_row(
                        update_id,
                        message_id,
                        parsed,
                        plan.status,
                        plan.error_message,
                        _now(),
                    )
                ],
            }
        ],
    )
    return plan


def dedupe_key(text: str) -> str:
    """A stable non-PII id for the shadow log: the signed Request Transaction ID.

    TODO(KAN-318): confirm the form's payload always carries a ``Request Transaction
    ID:`` line. Until then fall back to Origin Identity (base64 SPKI, non-PII and stable
    per requester) so the shadow log still has a key instead of ''.
    """
    match = re.search(r"Request Transaction ID:\s*(\S+)", text or "")
    if match:
        return match.group(1)
    return _clean(parse_fields(text).get("origin_identity", ""))


SPEC = register(
    FlowSpec(
        name=FLOW,
        event_tags=(TAG,),
        spreadsheet_id=TELEGRAM_SPREADSHEET_ID,
        handler=handle,
        dedupe_key=dedupe_key,
        claim=claim,
        release=release,
        open_claims=open_claims,
        replaces_actions=(GAS_ACTION,),
    )
)
