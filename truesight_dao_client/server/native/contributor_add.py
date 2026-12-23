#!/usr/bin/env python3
"""[KAN-314] [CONTRIBUTOR ADD EVENT] native port.

Python port of ``processPendingContributorAdds_`` in tokenomics
``google_app_scripts/1m8IZPs1vFN99cuu-39kbC-OGXggRVtJtXq5rfSB0M1sCQjMdolEUDuGU/
ContributorAddHandler.js`` (project "TDG - Telegram Identity Management"; line
numbers below are that file), for the one submission Edgar just received.

What Apps Script does for one event (:137-202)
==============================================
1. Skip the event when its update id is already on the ``New Contributor`` tab
   (col A, :146) -- that tab is the only dedupe gate.
2. ``parseContributorAddEvent_`` (:326): the first line must carry the tag, then
   ``- Contributor Name:`` / ``- Contributor Email:`` / ``- Submitted At:`` lines.
   A failure is recorded as ``parse_error`` with the reason in Notes.
3. Name, then email, already on ``Contributors contact information`` (case-folded,
   :173/:179) -> ``duplicate`` with the existing row in Notes.
4. Otherwise the name goes in col A and the email in col D of the FIRST row whose col
   A is blank (:295), and the audit row says ``added``.
5. One ``New Contributor`` row A:G records the outcome.

Cron coexistence -- the claim
=============================
:func:`claim` appends the ``New Contributor`` row with Status ``EDGAR CLAIMED`` before
the intake row exists, so Apps Script (still the backstop) sees the update id and
skips the event. :func:`handle` fills that row in one write; :func:`release` blanks it
while it still says CLAIMED, which hands the event back to Apps Script unchanged.

Deliberate differences from Apps Script
=======================================
* No ``ensureContributorAddDedupSheet_`` (:233): a missing tab is an error, never a
  silently created one.
* A name or email that Sheets would read as a formula is written as text.
* The ``dao_members.json`` refresh (:211) is left to the Apps Script
  ``refreshDaoMembersCacheFromTrigger_`` cron, which stays on (follow-up before Gate C).
* ``sendOnboardingInvitation`` (the second routing target) stays on Apps Script.
* Like Apps Script there is NO authority check: any verified signer may add a
  contributor. Edgar's route does not restrict the tag either.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone

from ..sheets import base as sheets
from .base import FlowSpec, IntakeMeta, NativeContext, NotApplicable, register

logger = logging.getLogger("dao_protocol.native.contributor_add")

FLOW = "contributor_add"
TAG = "[CONTRIBUTOR ADD EVENT]"
GAS_ACTION = "processContributorAddsFromTelegramChatLogs"

OPS_SHEET_ID = "1qbZZhf-_7xzmDTriaJVWj6OZshyQsFkdsAV8-pyzASQ"
DEDUP_TAB = "New Contributor"
MAIN_LEDGER_ID = "1GE7PUq-UT6x2rBN-Q2ksogbWpgyuh2SaxJyG_uEK6PU"
CONTRIBUTORS_TAB = "Contributors contact information"

# "New Contributor" columns A:G (CA_DEDUP_HEADERS, :50).
DEDUP_WIDTH = 7
D_UPDATE_ID = 0
D_STATUS = 4

CLAIMED = "EDGAR CLAIMED"
ADDED = "added"
DUPLICATE = "duplicate"
PARSE_ERROR = "parse_error"

NAME_PREFIX = "- Contributor Name:"
EMAIL_PREFIX = "- Contributor Email:"
SUBMITTED_PREFIX = "- Submitted At:"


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


# --------------------------------------------------------------------------- parsing


@dataclass(frozen=True)
class Parsed:
    name: str = ""
    email: str = ""
    submitted_at: str = ""
    error: str = ""


def parse(text: str) -> Parsed:
    """``parseContributorAddEvent_`` (:326), message for message."""
    lines = [line.strip() for line in str(text or "").split("\n")]
    if TAG not in lines[0]:
        return Parsed(error="Missing event tag.")

    def pluck(prefix: str) -> str:
        found = next((line for line in lines if line.startswith(prefix)), None)
        return found[len(prefix) :].strip() if found is not None else ""

    name, email, submitted_at = pluck(NAME_PREFIX), pluck(EMAIL_PREFIX), pluck(SUBMITTED_PREFIX)
    if not name:
        return Parsed(error="Missing - Contributor Name: line.")
    if not email:
        return Parsed(name=name, error="Missing - Contributor Email: line.")
    if "@" not in email:
        return Parsed(
            name=name,
            email=email,
            submitted_at=submitted_at,
            error='Contributor Email does not contain "@".',
        )
    return Parsed(name=name, email=email, submitted_at=submitted_at)


# --------------------------------------------------------------------------- sheet reads


def _dedup_rows() -> list:
    return sheets.get_values(OPS_SHEET_ID, f"{_q(DEDUP_TAB)}!A2:G") or []


def _claimed_row(update_id: str) -> int | None:
    """Sheet row of OUR claim for ``update_id`` (the last one, if ever two)."""
    rows = _dedup_rows()
    for i in range(len(rows) - 1, -1, -1):
        row = rows[i]
        if _s(_cell(row, D_UPDATE_ID)) == update_id and _s(_cell(row, D_STATUS)) == CLAIMED:
            return i + 2
    return None


@dataclass(frozen=True)
class Directory:
    names: dict
    emails: dict
    first_empty: int


def read_directory() -> Directory:
    """``getExistingContributorNames_`` / ``Emails_`` / ``findFirstEmptyContributorRow_``.

    One read of A2:D. Row numbers are 1-based sheet rows, first occurrence wins for
    the first blank col A; the maps keep the LAST row per key, as the JS loops do.
    """
    rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(CONTRIBUTORS_TAB)}!A2:D") or []
    names: dict[str, int] = {}
    emails: dict[str, int] = {}
    first_empty = None
    for i, row in enumerate(rows):
        number = i + 2
        name = _s(_cell(row, 0)).lower()
        email = _s(_cell(row, 3)).lower()
        if name:
            names[name] = number
        elif first_empty is None:
            first_empty = number
        if email:
            emails[email] = number
    return Directory(names, emails, first_empty if first_empty is not None else len(rows) + 2)


# --------------------------------------------------------------------------- rows


def dedup_row(update_id: str, parsed: Parsed, status: str, notes: str, processed_at: str) -> list:
    """``dedupRowToArray_`` (:351)."""
    return [
        update_id,
        _text(parsed.submitted_at),
        _text(parsed.name),
        _text(parsed.email),
        status,
        _text(notes),
        processed_at,
    ]


@dataclass
class Plan:
    outcome: str = ""
    status: str = ""
    notes: str = ""
    contributor_row: int | None = None


def plan_for(parsed: Parsed, directory: Directory) -> Plan:
    """The disposition Apps Script would record (:163-200)."""
    if parsed.error:
        return Plan(outcome="REJECTED", status=PARSE_ERROR, notes=parsed.error)
    name_row = directory.names.get(parsed.name.strip().lower())
    if name_row:
        return Plan(
            outcome="DUPLICATE",
            status=DUPLICATE,
            notes=f'Contributor name "{parsed.name}" already exists at row {name_row}.',
        )
    email_row = directory.emails.get(parsed.email.strip().lower())
    if email_row:
        return Plan(
            outcome="DUPLICATE",
            status=DUPLICATE,
            notes=f'Contributor email "{parsed.email}" already exists at row {email_row}.',
        )
    row = directory.first_empty
    return Plan(
        outcome="ADDED",
        status=ADDED,
        notes=f"Added to Contributors contact information row {row}.",
        contributor_row=row,
    )


# --------------------------------------------------------------------------- claim / release


def claim(meta: IntakeMeta) -> None:
    """Append the ``New Contributor`` row Apps Script dedupes on, before the intake row."""
    update_id = _s(meta.update_id)
    if not update_id:
        raise NotApplicable("no update id to claim")
    if any(_s(_cell(r, D_UPDATE_ID)) == update_id for r in _dedup_rows()):
        raise NotApplicable(f"update id {update_id} is already on {DEDUP_TAB}")
    parsed = parse(meta.text)
    sheets.append_row_raw(
        OPS_SHEET_ID, f"{_q(DEDUP_TAB)}!A:G", dedup_row(update_id, parsed, CLAIMED, "", _now())
    )


def release(meta: IntakeMeta) -> None:
    """Blank OUR still-open claim so Apps Script processes the event; never a result."""
    row = _claimed_row(_s(meta.update_id))
    if row is None:
        logger.info("contributor_add: no open claim to release for %s", meta.update_id)
        return
    sheets.batch_update(
        OPS_SHEET_ID, [{"range": f"{_q(DEDUP_TAB)}!A{row}:G{row}", "values": [[""] * DEDUP_WIDTH]}]
    )


def open_claims() -> list[str]:
    """KAN-312: update ids still carrying the claim marker."""
    return [
        _s(_cell(r, D_UPDATE_ID))
        for r in _dedup_rows()
        if _s(_cell(r, D_STATUS)) == CLAIMED and _s(_cell(r, D_UPDATE_ID))
    ]


# --------------------------------------------------------------------------- handle


def handle(ctx: NativeContext) -> Plan:
    """Add (or refuse) one claimed contributor and record the outcome."""
    parsed = parse(ctx.text)
    if ctx.dry_run:
        return plan_for(parsed, read_directory())
    if ctx.intake is None:
        raise RuntimeError("contributor_add: no intake meta -- nothing claimed to complete")
    update_id = _s(ctx.intake.update_id)
    audit_row = _claimed_row(update_id)
    if audit_row is None:
        raise RuntimeError(f"contributor_add: claimed row for {update_id} is gone")

    plan = plan_for(parsed, read_directory())
    if plan.contributor_row is not None:
        row = plan.contributor_row
        # Destination guard: the row must still be blank in A and D under our lock.
        got = sheets.get_values(MAIN_LEDGER_ID, f"{_q(CONTRIBUTORS_TAB)}!A{row}:D{row}") or [[]]
        current = got[0] if got else []
        if _s(_cell(current, 0)) or _s(_cell(current, 3)):
            raise RuntimeError(f"contributor_add: contributor row {row} is no longer empty")
        sheets.batch_update(
            MAIN_LEDGER_ID,
            [
                {"range": f"{_q(CONTRIBUTORS_TAB)}!A{row}", "values": [[_text(parsed.name)]]},
                {"range": f"{_q(CONTRIBUTORS_TAB)}!D{row}", "values": [[_text(parsed.email)]]},
            ],
        )
    sheets.batch_update(
        OPS_SHEET_ID,
        [
            {
                "range": f"{_q(DEDUP_TAB)}!A{audit_row}:G{audit_row}",
                "values": [dedup_row(update_id, parsed, plan.status, plan.notes, _now())],
            }
        ],
    )
    return plan


def dedupe_key(text: str) -> str:
    """A stable non-PII id for the shadow log: the signed Request Transaction ID."""
    m = re.search(r"Request Transaction ID:\s*(\S+)", text or "")
    return m.group(1) if m else ""


SPEC = register(
    FlowSpec(
        name=FLOW,
        event_tags=(TAG,),
        spreadsheet_id=OPS_SHEET_ID,
        handler=handle,
        dedupe_key=dedupe_key,
        claim=claim,
        release=release,
        open_claims=open_claims,
        replaces_actions=(GAS_ACTION,),
    )
)
