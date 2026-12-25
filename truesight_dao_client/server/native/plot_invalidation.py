#!/usr/bin/env python3
"""[KAN-318] [PLOT INVALIDATION EVENT] native port.

Python port of ``processPlotInvalidationFromTelegramChatLogs`` in tokenomics
``google_app_scripts/1UrBgqLnnQc6PV4-gMIDh2SYwWu62wTdSrV30xk9q_eVr2UdoxdzXN38v/
process_plot_invalidation.gs`` (301 lines; line numbers below are that file), for the one
submission Edgar just received.

What Apps Script does for one event
===================================
1. The cron scans ``Telegram Chat Logs`` for rows carrying
   ``PLOT_INVALIDATION_EVENT_MARKER`` (:24) and dedupes on the intake row's **column D =
   Telegram Message ID** (the VALUE) against the set of message ids already present in
   **column B (Telegram Message ID) of the ``Plot Invalidation`` tracking tab** --
   ``getProcessedPlotInvalidationMessageIds_`` (:74) reads ``getRange(2, 1, lastRow-1, 2)``
   and keeps ``data[i][1]``. So the tracking tab is the ONLY dedupe gate, and it is a
   DESTINATION-tab gate.
2. ``extractPlotInvalidationInfo_`` (:53) label-grabs ``Plot ID`` / ``Reason`` /
   ``Retractor Email`` with a case-insensitive ``label:\s*([^\n]+)`` regex. A missing plot
   id or reason is a SILENT SKIP -- no tracking row is written.
3. A SERVER-SIDE role gate (:142 ``piIsGovernorOrSentinel_``) decides: only a governor or
   sentinel email may invalidate. The allowlist is auto-derived from ``dao_members.json``
   in the treasury-cache repo (:111 ``piFetchGovernorSentinelEmails_``) and falls back to
   the static script property ``PI_GOVERNOR_SENTINEL_EMAILS``. If BOTH are unavailable it
   deliberately FAILS CLOSED (no one may invalidate). A refused submission still writes a
   tracking row, carrying status ``REJECTED_ROLE``.
4. ``piMarkPlotInvalid_`` finds the ``SunMint Plots`` row whose Plot ID matches (trimmed,
   lowercased) and sets ``Status = 'invalid'``, plus ``Invalidated By`` /
   ``Invalidated Reason`` / ``Invalidated At`` -- creating those three columns when they do
   not exist yet. A plot that cannot be found (or a tab with no ``Status`` column) writes
   NOTHING and the tracking row records ``PLOT_NOT_FOUND``.
5. ``pingPlotsIndexRebuild_`` (:363, defined in process_farm_boundary_evidence.gs) is
   pinged ONLY when at least one plot actually flipped to invalid.

Cron coexistence -- the claim
=============================
:func:`claim` appends a BARE tracking row carrying the message id in col B (and the claim
status in col F) before the intake row exists, so the Apps Script cron's
``getProcessedPlotInvalidationMessageIds_`` set already contains it and the cron skips the
event. :func:`handle` FILLS that same row in ONE batch_update; :func:`release` blanks it
only while it is still a bare claim, which hands the event back to Apps Script unchanged.

Deliberate differences from Apps Script
=======================================
* A missing tracking tab is an error, never a silently created one (the GAS inserts it).
* The GAS writes the status and audit cells with individual ``setValue`` calls; here the
  plot cells, any new header cells and the tracking row go out in ONE ``batch_update``
  (atomic), so a plot can never be left half-invalidated.
* Any string Sheets would read as a formula is written as text.
* The static allowlist override is read from the env var
  ``DAO_PROTOCOL_PLOT_INVALIDATION_ALLOWLIST`` -- a native process has no Apps Script
  properties. TODO(KAN-318): keep it in sync with ``PI_GOVERNOR_SENTINEL_EMAILS`` if a
  governor wants the two byte-identical.
* A skipped event blanks its own bare claim row: the GAS writes no tracking row for it
  either, so leaving a marker behind would only poison the dedupe set.
* No ``LockService``: the runner holds the per-spreadsheet advisory lock, and the GAS lock
  only existed to serialize the read-then-append dedupe.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone

import requests

from ..sheets import base as sheets
from .base import FlowSpec, IntakeMeta, NativeContext, NotApplicable, register

logger = logging.getLogger("dao_protocol.native.plot_invalidation")

FLOW = "plot_invalidation"
TAG = "[PLOT INVALIDATION EVENT]"  # PLOT_INVALIDATION_EVENT_MARKER (:24)
GAS_ACTION = "processPlotInvalidationFromTelegramChatLogs"

# PI_SHEET_ID (:40). The GAS reached the tracking tab and Telegram Chat Logs through
# SOURCE_SHEET_URL; as in native/farm_boundary.py those resolve to this same workbook.
SHEET_ID = "1qbZZhf-_7xzmDTriaJVWj6OZshyQsFkdsAV8-pyzASQ"
TRACKING_TAB = "Plot Invalidation"  # PI_TRACKING_TAB (:27)
PLOTS_TAB = "SunMint Plots"  # PI_PLOTS_TAB (:39)

# PI_TRACKING_HEADERS (:28-36), columns A:G.
TRACKING_HEADERS = (
    "Telegram Update ID",
    "Telegram Message ID",
    "Plot ID",
    "Reason",
    "Retractor Email",
    "Status",
    "Processed Timestamp",
)
TRACKING_WIDTH = len(TRACKING_HEADERS)
# Col B -- what getProcessedPlotInvalidationMessageIds_ actually dedupes on (:80).
D_MESSAGE_ID = 1
# Col F -- Status.
D_STATUS = 5

CLAIMED = "EDGAR CLAIMED"
PROCESSED = "PROCESSED"
REJECTED_ROLE = "REJECTED_ROLE"
PLOT_NOT_FOUND = "PLOT_NOT_FOUND"
SKIPPED = "SKIPPED"

INVALID_STATUS = "invalid"

# piMarkPlotInvalid_ header lists, verbatim.
PLOT_ID_COLS = ("plot id", "plot")
STATUS_COLS = ("status",)
INVALIDATED_BY_COLS = ("invalidated by", "invalidated_by")
INVALIDATED_REASON_COLS = ("invalidated reason", "invalidated_reason", "reason")
INVALIDATED_AT_COLS = ("invalidated at", "invalidated_at")
INVALIDATED_BY_HEADER = "Invalidated By"
INVALIDATED_REASON_HEADER = "Invalidated Reason"
INVALIDATED_AT_HEADER = "Invalidated At"

# Role gate (:111-:170).
DAO_MEMBERS_URL = (
    "https://raw.githubusercontent.com/TrueSightDAO/treasury-cache/main/dao_members.json"
)
DAO_MEMBERS_TIMEOUT_S = 20
# Native stand-in for the PI_GOVERNOR_SENTINEL_EMAILS script property.
ALLOWLIST_ENV = "DAO_PROTOCOL_PLOT_INVALIDATION_ALLOWLIST"
GOVERNOR_SENTINEL_ROLES = ("governor", "sentinel")

# pingPlotsIndexRebuild_ (:363): repository_dispatch to the sunmint repo.
GITHUB_PAT_ENV = "DAO_PROTOCOL_GITHUB_PAT"
REBUILD_REPO = "TrueSightDAO/sunmint"
REBUILD_EVENT = "plots-index-rebuild"
GITHUB_TIMEOUT_S = 20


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


def _col_letter(idx: int) -> str:
    """0-based column index -> A1 column letters (0 -> A, 26 -> AA)."""
    letters = ""
    n = idx + 1
    while n:
        n, rem = divmod(n - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


# --------------------------------------------------------------------------- parsing


def normalize(message: str) -> str:
    """``normalizePlotInvalidationMessage_`` (:48)."""
    return str(message or "").replace("\r\n", "\n")


@dataclass(frozen=True)
class Parsed:
    plot_id: str = ""
    reason: str = ""
    retractor_email: str = ""
    public_signature: str = ""


_SIG_RE = re.compile(r"My Digital Signature:\s*([^\n]+)", re.IGNORECASE)


def _grab(message: str, label: str) -> str:
    """``grab()`` in extractPlotInvalidationInfo_ (:57)."""
    m = re.search(label + r":\s*([^\n]+)", message, re.IGNORECASE)
    return _s(m.group(1)) if m else ""


def parse(text: str) -> Parsed:
    """``extractPlotInvalidationInfo_`` (:53)."""
    m = normalize(text)
    sig = _SIG_RE.search(m)
    return Parsed(
        plot_id=_grab(m, "Plot ID"),
        reason=_grab(m, "Reason"),
        retractor_email=_grab(m, "Retractor Email"),
        public_signature=_s(sig.group(1)) if sig else "",
    )


# --------------------------------------------------------------------------- role gate


def _roles_of(entry: dict) -> set:
    """Roles carried by a dao_members.json contributor entry.

    TODO(KAN-318): the GAS filter lines that read the role field are not reproduced
    verbatim here -- verify the exact key against process_plot_invalidation.gs :120-:135
    (this reads roles / role, plus the is_governor / is_sentinel booleans).
    """
    raw: list = []
    for key in ("roles", "role"):
        value = entry.get(key)
        if isinstance(value, list):
            raw.extend(value)
        elif value:
            raw.append(value)
    return {_s(v).lower() for v in raw if _s(v)}


def governor_sentinel_emails() -> list:
    """``piFetchGovernorSentinelEmails_`` (:111). [] on any failure."""
    try:
        resp = requests.get(DAO_MEMBERS_URL, timeout=DAO_MEMBERS_TIMEOUT_S)
        if resp.status_code != 200:
            logger.warning(
                "plot_invalidation: dao_members fetch HTTP %s - falling back", resp.status_code
            )
            return []
        payload = resp.json()
    except Exception:  # noqa: BLE001 - the GAS logs and falls back
        logger.warning("plot_invalidation: dao_members fetch error - falling back", exc_info=True)
        return []
    out: list = []
    contribs = payload.get("contributors") if isinstance(payload, dict) else None
    for entry in contribs if isinstance(contribs, list) else []:
        if not isinstance(entry, dict):
            continue
        roles = _roles_of(entry)
        if not (
            roles.intersection(GOVERNOR_SENTINEL_ROLES)
            or entry.get("is_governor")
            or entry.get("is_sentinel")
        ):
            continue
        email = _s(entry.get("email")).lower()
        if email:
            out.append(email)
    return out


def is_governor_or_sentinel(email: str) -> bool:
    """``piIsGovernorOrSentinel_`` (:142). Fails CLOSED when both sources are unavailable."""
    if not email:
        return False
    needle = _s(email).lower()
    live = governor_sentinel_emails()
    if live:
        return needle in live
    raw = _s(os.environ.get(ALLOWLIST_ENV))
    if not raw:
        logger.warning(
            "plot_invalidation: allowlist unavailable (fetch failed + %s unset) - failing closed",
            ALLOWLIST_ENV,
        )
        return False
    return needle in {_s(part).lower() for part in raw.split(",") if _s(part)}


# --------------------------------------------------------------------------- plots tab


def _plans_header_index(header: list, names: tuple) -> int:
    """``piHeaderIndex_`` (:88): exact match first, then prefix match. 0-based."""
    lowered = [_s(h).lower() for h in header]
    for name in names:
        if name in lowered:
            return lowered.index(name)
    for name in names:
        for col, cell in enumerate(lowered):
            if cell and cell.startswith(name):
                return col
    return -1


def read_plots() -> tuple:
    """Header row and data rows of the SunMint Plots tab."""
    rows = sheets.get_values(SHEET_ID, f"{_q(PLOTS_TAB)}!A1:ZZ") or []
    if not rows:
        return [], []
    return list(rows[0]), [list(r) for r in rows[1:]]


@dataclass(frozen=True)
class PlotPlan:
    """What ``piMarkPlotInvalid_`` would write, computed without touching the sheet."""

    row_found: bool = False
    status_set: bool = False
    plot_row: int | None = None
    header_cells: tuple = ()  # ((0-based col, header name), ...) written to row 1
    cells: tuple = ()  # ((0-based col, value), ...) written to the plot row


def plan_plot_invalidation(
    plot_id: str, reason: str, retractor_email: str, header: list, rows: list
) -> PlotPlan:
    """``piMarkPlotInvalid_`` as a pure plan (no writes)."""
    if not plot_id or not header:
        return PlotPlan()
    plot_col = _plans_header_index(header, PLOT_ID_COLS)
    if plot_col == -1:
        return PlotPlan()

    key = _s(plot_id).lower()
    plot_row = None
    for i, row in enumerate(rows):
        if _s(_cell(row, plot_col)).lower() == key:
            plot_row = i + 2  # 1-based sheet row (row 1 is the header)
            break
    if plot_row is None:
        return PlotPlan()

    status_col = _plans_header_index(header, STATUS_COLS)
    if status_col == -1:
        return PlotPlan()

    by_col = _plans_header_index(header, INVALIDATED_BY_COLS)
    reason_col = _plans_header_index(header, INVALIDATED_REASON_COLS)
    at_col = _plans_header_index(header, INVALIDATED_AT_COLS)
    last = len(header)  # 0-based index of the next free column
    header_cells: list = []
    if by_col == -1:
        header_cells.append((last, INVALIDATED_BY_HEADER))
        by_col = last
        last += 1
    if reason_col == -1:
        header_cells.append((last, INVALIDATED_REASON_HEADER))
        reason_col = last
        last += 1
    if at_col == -1:
        header_cells.append((last, INVALIDATED_AT_HEADER))
        at_col = last

    cells = [
        (status_col, INVALID_STATUS),
        (by_col, _s(retractor_email) or "unknown"),
        (reason_col, _s(reason)),
        (at_col, _now()),
    ]
    return PlotPlan(
        row_found=True,
        status_set=True,
        plot_row=plot_row,
        header_cells=tuple(header_cells),
        cells=tuple(cells),
    )


# --------------------------------------------------------------------------- tracking tab


def _tracking_rows() -> list:
    return sheets.get_values(SHEET_ID, f"{_q(TRACKING_TAB)}!A2:G") or []


def _claimed_row(message_id: str):
    """Sheet row of OUR claim for ``message_id`` (the last one, if ever two)."""
    rows = _tracking_rows()
    for i in range(len(rows) - 1, -1, -1):
        row = rows[i]
        if _s(_cell(row, D_MESSAGE_ID)) == message_id and _s(_cell(row, D_STATUS)) == CLAIMED:
            return i + 2
    return None


def _bare_claim_row(message_id: str):
    """Our claim row only while it carries nothing but the marker -- never a result."""
    rows = _tracking_rows()
    for i in range(len(rows) - 1, -1, -1):
        row = rows[i]
        if _s(_cell(row, D_MESSAGE_ID)) != message_id:
            continue
        if _s(_cell(row, D_STATUS)) != CLAIMED:
            continue
        if any(
            _s(_cell(row, c)) for c in range(TRACKING_WIDTH) if c not in (D_MESSAGE_ID, D_STATUS)
        ):
            continue
        return i + 2
    return None


def tracking_row(
    update_id: str,
    message_id: str,
    plot_id: str,
    reason: str,
    retractor_email: str,
    status: str,
    timestamp: str,
) -> list:
    """The A:G tracking row, in PI_TRACKING_HEADERS order."""
    return [
        _text(update_id),
        _text(message_id),
        _text(plot_id),
        _text(reason),
        _text(retractor_email),
        status,
        timestamp,
    ]


# --------------------------------------------------------------------------- claim / release


def claim(meta: IntakeMeta) -> None:
    """Append the bare tracking row the GAS dedupes on, BEFORE the intake row exists."""
    message_id = _s(meta.message_id)
    if not message_id:
        raise NotApplicable("no message id to claim")
    if any(_s(_cell(r, D_MESSAGE_ID)) == message_id for r in _tracking_rows()):
        raise NotApplicable(f"message id {message_id} is already on {TRACKING_TAB}")
    row = [""] * TRACKING_WIDTH
    row[D_MESSAGE_ID] = _text(message_id)
    row[D_STATUS] = CLAIMED
    sheets.append_row_raw(SHEET_ID, f"{_q(TRACKING_TAB)}!A:G", row)


def _blank(row: int) -> None:
    sheets.batch_update(
        SHEET_ID,
        [
            {
                "range": f"{_q(TRACKING_TAB)}!A{row}:G{row}",
                "values": [[""] * TRACKING_WIDTH],
            }
        ],
    )


def release(meta: IntakeMeta) -> None:
    """Blank OUR still-bare claim so Apps Script processes the event; never a result."""
    row = _bare_claim_row(_s(meta.message_id))
    if row is None:
        logger.info("plot_invalidation: no bare claim to release for %s", meta.message_id)
        return
    _blank(row)


def open_claims() -> list:
    """KAN-312: message ids still carrying the claim marker."""
    return [
        _s(_cell(r, D_MESSAGE_ID))
        for r in _tracking_rows()
        if _s(_cell(r, D_STATUS)) == CLAIMED and _s(_cell(r, D_MESSAGE_ID))
    ]


# --------------------------------------------------------------------------- handle


def handle(ctx: NativeContext) -> dict:
    """One loop iteration of ``piProcessPlotInvalidationLocked_``.

    Everything it decides is computed first, without writing: the role gate, whether the
    plot row exists, and every cell that would change. Only in a live (non dry_run) run
    are the plot cells and the tracking row sent, together, in ONE batch_update.
    """
    parsed = parse(ctx.text)

    status = SKIPPED
    plot_plan = PlotPlan()
    if not parsed.plot_id or not parsed.reason:
        # The GAS skips this silently and writes NO tracking row.
        logger.info("plot_invalidation: skipping (missing Plot ID / Reason)")
    else:
        if is_governor_or_sentinel(parsed.retractor_email):
            status = PROCESSED
        else:
            status = REJECTED_ROLE
            logger.info("plot_invalidation: role gate refused %s", parsed.retractor_email)
        if status == PROCESSED:
            header, rows = read_plots()
            plot_plan = plan_plot_invalidation(
                parsed.plot_id, parsed.reason, parsed.retractor_email, header, rows
            )
            if not plot_plan.row_found:
                status = PLOT_NOT_FOUND

    invalidated = bool(plot_plan.status_set)
    result = {
        "flow": FLOW,
        "plot_id": parsed.plot_id,
        "reason": parsed.reason,
        "retractor_email": parsed.retractor_email,
        "status": status,
        "invalidated": invalidated,
        "plot_row": plot_plan.plot_row,
        "dry_run": ctx.dry_run,
    }
    if ctx.dry_run:
        return result
    if ctx.intake is None:
        raise RuntimeError("plot_invalidation: no intake meta -- nothing claimed to complete")
    message_id = _s(ctx.intake.message_id)
    audit_row = _claimed_row(message_id)
    if audit_row is None:
        raise RuntimeError(f"plot_invalidation: claimed row for {message_id} is gone")

    if status == SKIPPED:
        # The GAS writes no tracking row here either; do not leave a marker behind.
        _blank(audit_row)
        return result

    writes: list = []
    if invalidated:
        dest = plot_plan.plot_row
        for col, name in plot_plan.header_cells:
            writes.append(
                {
                    "range": f"{_q(PLOTS_TAB)}!{_col_letter(col)}1",
                    "values": [[_text(name)]],
                }
            )
        for col, value in plot_plan.cells:
            writes.append(
                {
                    "range": f"{_q(PLOTS_TAB)}!{_col_letter(col)}{dest}",
                    "values": [[_text(value)]],
                }
            )
    # FILL our claim row -- the write that turns the bare marker into the audit row.
    writes.append(
        {
            "range": f"{_q(TRACKING_TAB)}!A{audit_row}:G{audit_row}",
            "values": [
                tracking_row(
                    _s(ctx.intake.update_id),
                    message_id,
                    parsed.plot_id,
                    parsed.reason,
                    parsed.retractor_email,
                    status,
                    _now(),
                )
            ],
        }
    )
    sheets.batch_update(SHEET_ID, writes)
    if invalidated:
        # The GAS pings the plots-index rebuild only when a plot really flipped.
        ping_plots_index_rebuild()
    logger.info("plot_invalidation: %s plot=%s msg_id=%s", status, parsed.plot_id, message_id)
    return result


def ping_plots_index_rebuild() -> bool:
    """``pingPlotsIndexRebuild_`` (:363, process_farm_boundary_evidence.gs).

    Once Edgar handles the event the Apps Script never runs, so this dispatch has to live
    here or plots/index.geojson would keep listing a plot that is now invalid.
    """
    token = (os.environ.get(GITHUB_PAT_ENV) or "").strip()
    if not token:
        logger.info("plot_invalidation: ping skipped -- %s not set", GITHUB_PAT_ENV)
        return False
    try:
        resp = requests.post(
            f"https://api.github.com/repos/{REBUILD_REPO}/dispatches",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "User-Agent": "truesight-autopilot",
            },
            json={"event_type": REBUILD_EVENT},
            timeout=GITHUB_TIMEOUT_S,
        )
    except Exception:  # noqa: BLE001 - Apps Script logs and returns false
        logger.warning("plot_invalidation: plots-index-rebuild ping failed", exc_info=True)
        return False
    logger.info("plot_invalidation: ping plots-index-rebuild -> %s", resp.status_code)
    return resp.status_code in (202, 204)


def dedupe_key(text: str) -> str:
    """A stable non-PII id for the shadow log: the Plot ID this submission targets.

    TODO(KAN-318): the GAS dedupes on the intake row's Telegram Message ID (col D), which
    Edgar generates and which therefore never appears in the text -- parity can only join a
    shadowed plan to the Apps Script tracking row on the Plot ID.
    """
    return parse(text).plot_id


SPEC = register(
    FlowSpec(
        name=FLOW,
        event_tags=(TAG,),
        spreadsheet_id=SHEET_ID,
        handler=handle,
        dedupe_key=dedupe_key,
        claim=claim,
        release=release,
        open_claims=open_claims,
        replaces_actions=(GAS_ACTION,),
    )
)
