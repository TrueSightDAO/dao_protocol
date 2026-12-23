#!/usr/bin/env python3
"""[KAN-314] [CONTRIBUTOR ADD EVENT] native port.

Python port of ``processContributorAddsFromTelegramChatLogs`` /
``processPendingContributorAdds_`` / ``parseContributorAddEvent_`` /
``findFirstEmptyContributorRow_`` in tokenomics
``google_app_scripts/1m8IZPs1vFN99cuu-39kbC-OGXggRVtJtXq5rfSB0M1sCQjMdolEUDuGU/ContributorAddHandler.js``
("TDG - Telegram Identity Management", wired from ``Code.js:93``).

What Apps Script does for one event
===================================
1. Every update id already present in the ``New Contributor`` dedup tab (col A) is
   skipped, WHATEVER its status -- that tab IS the dedupe gate, exactly as the
   ``Scored Expense Submissions`` hash is for KAN-300.
2. ``parseContributorAddEvent_`` plucks ``- Contributor Name:`` / ``- Contributor
   Email:`` / ``- Submitted At:``. A missing tag, a missing name/email line, or an
   email with no ``@`` becomes ``parse_error`` carrying the parser's own message.
3. A name or email already in ``Contributors contact information`` (col A = name,
   col D = email, compared lowercased) becomes ``duplicate``.
4. Otherwise the name (col A) and email (col D) are written to THE FIRST EMPTY ROW IN
   COLUMN A -- deliberately not ``getLastRow() + 1``: the sheet carries residual data
   in non-A columns from prior misplaced writes, so a last-row append would land
   somewhere Apps Script would never look.
5. The dedup rows are appended in ONE batched ``setValues``.
6. ``processed > 0`` pings the dao_members.json cache publisher, wrapped so a cache
   failure only LOGS.

Cron coexistence -- the claim
=============================
The dedup tab is the only gate the Apps Script run checks, so :func:`claim` appends
the ``New Contributor`` row itself (status ``EDGAR CLAIMED``) BEFORE the intake row
exists: an Apps Script run that starts afterwards sees the update id and skips the
submission. :func:`handle` re-reads that row, writes the real status (``added`` /
``duplicate`` / ``parse_error``) plus the notes, and fills in the parsed fields.
:func:`release` blanks the row ONLY while it is still un-resolved, so Apps Script
processes the event as if Edgar never had; a resolved row is never handed back.

Deliberate differences from Apps Script
=======================================
* **No dao_members.json cache ping** (:``publishDaoMembersCacheToGithub_``): Edgar
  holds no publish secret. The publisher's own scheduled run picks the new
  contributor up -- the same difference KAN-300 and KAN-302 document.
* ``replaces_actions`` names ONLY ``processContributorAddsFromTelegramChatLogs``.
  ``dispatch.py`` also routes this tag to ``sendOnboardingInvitation``, which is a
  SEPARATE Apps Script action that this handler never calls (``ContributorAddHandler.js``
  contains no MailApp/GmailApp at all). Claiming it would silently stop onboarding
  email the moment the flag flipped.
* A user-typed value that would be read as a FORMULA (``=``, ``+``, ``-``, ``@``
  first) is written as text.
"""

from __future__ import annotations

import hashlib
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone

from ..sheets import base as sheets
from .base import FlowSpec, IntakeMeta, NativeContext, NotApplicable, register

logger = logging.getLogger(__name__)

FLOW = "contributor_add"
TAG = "[CONTRIBUTOR ADD EVENT]"
GAS_ACTION = "processContributorAddsFromTelegramChatLogs"

OPS_SHEET_ID = "1qbZZhf-_7xzmDTriaJVWj6OZshyQsFkdsAV8-pyzASQ"
MAIN_LEDGER_ID = "1GE7PUq-UT6x2rBN-Q2ksogbWpgyuh2SaxJyG_uEK6PU"

CHAT_LOGS_TAB = "Telegram Chat Logs"
DEDUP_TAB = "New Contributor"
CONTRIBUTORS_TAB = "Contributors contact information"

# Telegram Chat Logs: col A update id, col G message content (per ContributorAddHandler.js).
CL_UPDATE_ID = 0
CL_TEXT = 6

# Contributors contact information: col A = name, col D = email.
CA_NAME_COL = 0
CA_EMAIL_COL = 3

# New Contributor dedup tab: 7 columns.
DEDUP_WIDTH = 7
D_UPDATE_ID = 0
D_SUBMITTED_AT = 1
D_NAME = 2
D_EMAIL = 3
D_STATUS = 4
D_NOTES = 5
D_PROCESSED_AT = 6

CLAIMED = "EDGAR CLAIMED"
ADDED = "added"
DUPLICATE = "duplicate"
PARSE_ERROR = "parse_error"

# Apps Script reads column A in 500-row batches; mirrored only for the doc comment --
# the port reads the whole column in one get_values call.
GAS_BATCH_SIZE = 500


# --------------------------------------------------------------------------- helpers


def _q(tab: str) -> str:
    """A1-quote a tab name."""
    return "'" + tab.replace("'", "''") + "'"


def _cell(row: list, idx: int) -> object:
    return row[idx] if 0 <= idx < len(row) else ""


def _s(value: object) -> str:
    return "" if value is None else str(value).strip()


def _text(value: object) -> object:
    """A user-typed string Sheets would read as a FORMULA is written as text."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@"):
        return "'" + value
    return value


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------- parse


@dataclass(frozen=True)
class ContributorAdd:
    """One parsed event. ``error`` is Apps Script's own message, verbatim."""

    name: str = ""
    email: str = ""
    submitted_at: str = ""
    error: str = ""


def parse(text: str) -> ContributorAdd:
    """Port of ``parseContributorAddEvent_``."""
    lines = [ln.strip() for ln in (text or "").split("\n")]
    if not lines or TAG not in lines[0]:
        return ContributorAdd(error="Missing event tag.")

    def pluck(prefix: str) -> str:
        found = next((ln for ln in lines if ln.startswith(prefix)), "")
        return found[len(prefix) :].strip() if found else ""

    name = pluck("- Contributor Name:")
    email = pluck("- Contributor Email:")
    submitted_at = pluck("- Submitted At:")

    if not name:
        return ContributorAdd(error="Missing - Contributor Name: line.")
    if not email:
        return ContributorAdd(name=name, error="Missing - Contributor Email: line.")
    if "@" not in email:
        return ContributorAdd(
            name=name,
            email=email,
            submitted_at=submitted_at,
            error='Contributor Email does not contain "@".',
        )
    return ContributorAdd(name=name, email=email, submitted_at=submitted_at)


# --------------------------------------------------------------------------- sheet reads


def _dedup_rows() -> list[list]:
    return sheets.get_values(OPS_SHEET_ID, f"{_q(DEDUP_TAB)}!A:G") or []


def read_processed_update_ids() -> dict[str, str]:
    """Port of ``readProcessedContributorUpdateIds_``: update id -> lowercased status."""
    rows = _dedup_rows()
    out: dict[str, str] = {}
    for i in range(1, len(rows)):
        update_id = _s(_cell(rows[i], D_UPDATE_ID))
        if update_id:
            out[update_id] = _s(_cell(rows[i], D_STATUS)).lower()
    return out


def _dedup_row_for(update_id: str) -> tuple[int | None, list]:
    """The 1-based row + values of OUR ``New Contributor`` row, or (None, [])."""
    if not _s(update_id):
        return None, []
    rows = _dedup_rows()
    for i in range(len(rows) - 1, 0, -1):
        if _s(_cell(rows[i], D_UPDATE_ID)) == _s(update_id):
            return i + 1, list(rows[i])
    return None, []


def _existing_by_column(col: int) -> dict[str, int]:
    """lowercased value -> 1-based row, from one Contributors column."""
    rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(CONTRIBUTORS_TAB)}!A:D") or []
    out: dict[str, int] = {}
    for i in range(1, len(rows)):
        value = _s(_cell(rows[i], col)).lower()
        if value:
            out[value] = i + 1
    return out


def existing_names() -> dict[str, int]:
    return _existing_by_column(CA_NAME_COL)


def existing_emails() -> dict[str, int]:
    return _existing_by_column(CA_EMAIL_COL)


def find_first_empty_contributor_row() -> int:
    """Port of ``findFirstEmptyContributorRow_``: the FIRST empty cell in column A.

    NOT ``getLastRow() + 1`` -- the sheet has residual non-A data, so Apps Script looks
    for the first gap in column A and the port must land on the same row.
    """
    rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(CONTRIBUTORS_TAB)}!A:A") or []
    for i in range(1, len(rows)):
        if not _s(_cell(rows[i], 0)):
            return i + 1
    return max(len(rows) + 1, 2)


# --------------------------------------------------------------------------- claim / release


def claim(meta: IntakeMeta) -> None:
    """Append the ``New Contributor`` row Apps Script dedupes on, before the intake row."""
    if not _s(meta.update_id):
        raise NotApplicable("no telegram update id; Apps Script dedupes on it")
    if _s(meta.update_id) in read_processed_update_ids():
        raise NotApplicable(f"update id {meta.update_id} is already in {DEDUP_TAB}")
    event = parse(meta.text)
    sheets.append_row_raw(
        OPS_SHEET_ID,
        f"{_q(DEDUP_TAB)}!A:G",
        [
            _text(_s(meta.update_id)),
            _text(event.submitted_at),
            _text(event.name),
            _text(event.email),
            CLAIMED,
            "",
            _now(),
        ],
    )


def release(meta: IntakeMeta) -> None:
    """Blank OUR still-claimed row so Apps Script processes the event; never a resolved one."""
    row, values = _dedup_row_for(meta.update_id)
    if row is None:
        logger.warning("contributor_add: no %s row to release for %s", DEDUP_TAB, meta.update_id)
        return
    if _s(_cell(values, D_STATUS)) != CLAIMED:
        logger.info("contributor_add: dedup row %s is resolved -- not releasing it", row)
        return
    sheets.batch_update(
        OPS_SHEET_ID,
        [{"range": f"{_q(DEDUP_TAB)}!A{row}:G{row}", "values": [[""] * DEDUP_WIDTH]}],
    )


def open_claims() -> list[str]:
    """KAN-312: update ids of dedup rows still carrying the claim marker."""
    rows = _dedup_rows()
    return [
        _s(_cell(rows[i], D_UPDATE_ID))
        for i in range(1, len(rows))
        if _s(_cell(rows[i], D_STATUS)) == CLAIMED and _s(_cell(rows[i], D_UPDATE_ID))
    ]


# --------------------------------------------------------------------------- handle


@dataclass
class Plan:
    outcome: str = ""
    status: str = ""
    reason: str = ""
    contributor_row: int | None = None
    details: dict = field(default_factory=dict)


def _update_dedup(row: int, event: ContributorAdd, status: str, notes: str) -> None:
    """Fill our claimed row: parsed fields + the real status + notes + processed_at."""
    sheets.batch_update(
        OPS_SHEET_ID,
        [
            {
                "range": f"{_q(DEDUP_TAB)}!B{row}:G{row}",
                "values": [
                    [
                        _text(event.submitted_at),
                        _text(event.name),
                        _text(event.email),
                        status,
                        notes,
                        _now(),
                    ]
                ],
            }
        ],
    )


def handle(ctx: NativeContext) -> Plan:
    """Complete one claimed contributor add."""
    event = parse(ctx.text)
    plan = Plan()

    if ctx.dry_run:
        plan.outcome = "DRY_RUN"
        plan.status = PARSE_ERROR if event.error else ADDED
        plan.reason = event.error
        return plan

    if ctx.intake is None:
        raise RuntimeError("contributor_add: no intake meta -- nothing claimed to complete")

    row, values = _dedup_row_for(ctx.intake.update_id)
    if row is None:
        raise RuntimeError(f"contributor_add: claimed dedup row for {ctx.intake.update_id} is gone")
    if _s(_cell(values, D_STATUS)) != CLAIMED:
        return Plan(outcome="DUPLICATE", status=_s(_cell(values, D_STATUS)))

    if event.error:
        _update_dedup(row, event, PARSE_ERROR, event.error)
        plan.outcome = "PARSE_ERROR"
        plan.status = PARSE_ERROR
        plan.reason = event.error
        logger.info("contributor_add: dedup row %s parse_error -- %s", row, event.error)
        return plan

    name_lower = event.name.strip().lower()
    email_lower = event.email.strip().lower()
    names = existing_names()
    if name_lower and name_lower in names:
        notes = f'Contributor name "{event.name}" already exists at row {names[name_lower]}.'
        _update_dedup(row, event, DUPLICATE, notes)
        plan.outcome = "DUPLICATE"
        plan.status = DUPLICATE
        plan.reason = notes
        return plan
    emails = existing_emails()
    if email_lower and email_lower in emails:
        notes = f'Contributor email "{event.email}" already exists at row {emails[email_lower]}.'
        _update_dedup(row, event, DUPLICATE, notes)
        plan.outcome = "DUPLICATE"
        plan.status = DUPLICATE
        plan.reason = notes
        return plan

    target = find_first_empty_contributor_row()
    sheets.batch_update(
        MAIN_LEDGER_ID,
        [
            {
                "range": f"{_q(CONTRIBUTORS_TAB)}!A{target}",
                "values": [[_text(event.name)]],
            },
            {
                "range": f"{_q(CONTRIBUTORS_TAB)}!D{target}",
                "values": [[_text(event.email)]],
            },
        ],
    )
    notes = f"Added to Contributors contact information row {target}."
    _update_dedup(row, event, ADDED, notes)
    plan.outcome = "PROCESSED"
    plan.status = ADDED
    plan.reason = notes
    plan.contributor_row = target
    return plan


# --------------------------------------------------------------------------- spec


def dedupe_key(text: str) -> str:
    """A stable NON-PII id for the shadow log.

    The update id Apps Script dedupes on is not in the message text, and the name and
    email must never reach the shadow log, so the key is a short hash of the pair.
    """
    event = parse(text)
    if not (event.name or event.email):
        return ""
    blob = f"{event.name.strip().lower()}|{event.email.strip().lower()}"
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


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
