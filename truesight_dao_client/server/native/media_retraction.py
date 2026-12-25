"""Native port of ``processMediaRetractionFromTelegramChatLogs`` (KAN-318).

One [MEDIA RETRACTION EVENT] submission = one Edgar intake row. The Apps Script
(``google_app_scripts/agroverse_qr_codes/process_media_retraction.gs``) scanned the whole
"Telegram Chat Logs" tab on a cron; here Edgar hands over ONE submission and this module
decides what that row should do, mirroring native/plot_invalidation.py.

What the flow does
==================
1. :func:`parse` pulls Plot ID / Media URLs / Reason / Retractor Email / Retraction
   Source / My Digital Signature / Request Transaction ID out of the message body.
2. :func:`gate_status` applies the 3-tier permission gate (v1): Tier 3 sentinel source,
   Tier 1 a submission whose signature Edgar resolved to a contributor, Tier 2 governor or
   sentinel. Anything else is recorded as ``PENDING_GOVERNOR`` and nothing is retracted
   (PR-B4 later approves it).
3. ``PROCESSED`` soft-invalidates the media: the URLs are appended to the plot row's
   "Invalidated Media" column on "SunMint Plots" (created when absent), and the plot
   Status flips to ``needs_revision`` when the plot has no remaining valid media (v1
   heuristic -- the <3-point rule lives in the extraction script per the design doc, so
   the media row itself is KEPT and the downstream GPS->polygon recalculation is what
   actually excludes invalidated media).
4. One row is appended to the "Media Retraction" tracking tab, deduped on col B
   (Telegram Message ID) -- the exact column the GAS
   ``getProcessedMediaRetractionMessageIds_`` set is built from.

Cron coexistence -- the claim row
=================================
:func:`claim` appends a BARE tracking row carrying the message id in col B (and the claim
status in col H) BEFORE the intake row exists, so the Apps Script cron set already
contains it and the cron skips the event. :func:`handle` FILLS that same row in ONE
batch_update; :func:`release` blanks it only while it is still a bare claim, which hands
the event back to Apps Script unchanged.

Deliberate differences from Apps Script
=======================================
* A missing tracking tab is an error, never a silently created one (the GAS calls
  ``insertSheet`` + ``appendRow``). TODO(KAN-318): confirm the "Media Retraction" tab
  already exists on the workbook before relying on this.
* The GAS writes the plot cells with individual ``setValue`` calls; here the plot cells,
  any new header cell and the tracking row go out in ONE ``batch_update`` (atomic), so a
  plot can never be left half-retracted.
* The GAS writes the "Invalidated Media" cell even when nothing new was added; here the
  cell is written only when at least one URL was newly retracted (rewriting an identical
  value is a no-op semantically).
* Any string Sheets would read as a formula is written as text.
* **The role gate is on the VERIFIED authority only.** The GAS accepts
  ``/gary|sophia|truesight/i`` against the typed ``Retractor Email`` line and resolves the
  tier-1 farmer through ``resolveContributorNameFromPublicSignature_``, so anyone who
  types a governor address passes. Here the gate is ``ctx.submitter`` (the signer Edgar
  resolved from the signature) or the governor / sentinel flags the route wrote on this
  submission Telegram Chat Logs row (cols S / T). The typed email is still what the
  tracking row records, exactly as in GAS.
* An event Apps Script would skip (no Plot ID, or no Media URLs, or no Reason) is refused
  at claim time, so no marker row is ever left in the dedupe set.
* No ``LockService``: Edgar hands over one submission, so there is no scan to serialise.
* No index-rebuild ping: this GAS flow does not ping one (unlike plot_invalidation).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone

from ..sheets import base as sheets
from .base import FlowSpec, IntakeMeta, NativeContext, NotApplicable, register

logger = logging.getLogger("dao_protocol.native.media_retraction")

FLOW = "media_retraction"
TAG = "[MEDIA RETRACTION EVENT]"  # MEDIA_RETRACTION_EVENT_MARKER
GAS_ACTION = "processMediaRetractionFromTelegramChatLogs"

# MR_SHEET_ID. As in native/plot_invalidation.py, the GAS reached the tracking tab and
# Telegram Chat Logs through SOURCE_SHEET_URL, which resolves to this same workbook.
SHEET_ID = "1qbZZhf-_7xzmDTriaJVWj6OZshyQsFkdsAV8-pyzASQ"
TRACKING_TAB = "Media Retraction"  # MR_TRACKING_TAB
PLOTS_TAB = "SunMint Plots"  # MR_PLOTS_TAB

# MR_TRACKING_HEADERS, columns A:I.
TRACKING_HEADERS = (
    "Telegram Update ID",
    "Telegram Message ID",
    "Plot ID",
    "Media URLs",
    "Reason",
    "Retractor Email",
    "Retraction Source",
    "Status",
    "Processed Timestamp",
)
TRACKING_WIDTH = len(TRACKING_HEADERS)
TRACKING_LAST_COL = "I"
# Col B -- the column getProcessedMediaRetractionMessageIds_ dedupes on.
D_MESSAGE_ID = 1
# Col H -- Status.
D_STATUS = 7

CLAIMED = "EDGAR CLAIMED"
PROCESSED = "PROCESSED"
PENDING_GOVERNOR = "PENDING_GOVERNOR"
PLOT_NOT_FOUND = "PLOT_NOT_FOUND"
SKIPPED = "SKIPPED"

NEEDS_REVISION = "needs_revision"

# mrSoftInvalidate_ header name lists, verbatim.
PLOT_ID_COLS = ("plot id", "plot")
FARM_ID_COLS = ("farm id", "farm")
INVALIDATED_MEDIA_COLS = ("invalidated media", "invalidated media urls")
MEDIA_COLS = ("media", "media urls")
STATUS_COLS = ("status",)
INVALIDATED_MEDIA_HEADER = "Invalidated Media"

# Telegram Chat Logs columns the route fills from the VERIFIED signature (KAN-311).
CHAT_LOGS_TAB = "Telegram Chat Logs"
CL_MESSAGE_ID = 3  # D  Telegram Message ID
CL_GOVERNOR = 18  # S  governor authority: YES for a verified governor / trusted agent
CL_SENTINEL = 19  # T  is_sentinel: TRUE for a verified sentinel

# Sheets treats a leading one of these as a formula.
_FORMULA_PREFIXES = ("=", "+", "-", "@")


# --------------------------------------------------------------------------- helpers


def _q(tab: str) -> str:
    """Quote a tab name for A1 notation."""
    return sheets.quoted_prefix(tab)


def _cell(row: list, idx: int) -> object:
    return row[idx] if 0 <= idx < len(row) and row[idx] is not None else ""


def _s(value: object) -> str:
    return str(value if value is not None else "").strip()


def _text(value: object) -> object:
    """A string Sheets would read as a formula is written as text."""
    if isinstance(value, str) and value[:1] in _FORMULA_PREFIXES:
        return "\u0027" + value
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


# --------------------------------------------------------------------------- parse


def normalize(message: str) -> str:
    """``normalizeMediaRetractionMessage_``."""
    return str(message or "").replace("\r\n", "\n")


@dataclass(frozen=True)
class Parsed:
    """What ``extractMediaRetractionInfo_`` reads out of one message body."""

    plot_id: str = ""
    media_urls: tuple = ()
    reason: str = ""
    retractor_email: str = ""
    retraction_source: str = ""
    public_signature: str = ""
    transaction_id: str = ""


_SIG_RE = re.compile(r"My Digital Signature:\s*([^\n]+)", re.IGNORECASE)
_TX_RE = re.compile(r"Request Transaction ID:\s*([^\n]+)", re.IGNORECASE)


def _grab(message: str, label: str) -> str:
    """``grab()`` in extractMediaRetractionInfo_.

    The GAS pattern is ``-\\s+<label>:\\s*([^\\n]+)``: the label must be a bulleted
    "- Label: value" line. The ``\\s*`` after the colon is kept verbatim from the GAS even
    though it can cross the newline on an EMPTY field (plot_invalidation tightened exactly
    this); not tightened here to stay faithful to this GAS function.
    TODO(KAN-318): confirm no live retraction message carries an empty field that would
    swallow the following line.
    """
    m = re.search(r"-\s+" + re.escape(label) + r":\s*([^\n]+)", message, re.IGNORECASE)
    return _s(m.group(1)) if m else ""


def parse(text: str) -> Parsed:
    """``extractMediaRetractionInfo_``."""
    message = normalize(text)
    sig = _SIG_RE.search(message)
    tx = _TX_RE.search(message)
    media_raw = _grab(message, "Media URLs")
    media_urls = tuple(u for u in (_s(part) for part in media_raw.split(",")) if u)
    return Parsed(
        plot_id=_grab(message, "Plot ID"),
        media_urls=media_urls,
        reason=_grab(message, "Reason"),
        retractor_email=_grab(message, "Retractor Email"),
        retraction_source=_grab(message, "Retraction Source"),
        public_signature=_s(sig.group(1)) if sig else "",
        transaction_id=_s(tx.group(1)) if tx else "",
    )


# --------------------------------------------------------------------------- role gate


def _chat_row(message_id: str) -> list:
    """The Telegram Chat Logs row of this submission (by col D message id), or []."""
    if not message_id:
        return []
    rows = sheets.get_values(SHEET_ID, f"{_q(CHAT_LOGS_TAB)}!A:T") or []
    for row in reversed(rows):
        if _s(_cell(row, CL_MESSAGE_ID)) == message_id:
            return row
    return []


def authorized(ctx: NativeContext) -> bool:
    """Verified governor or sentinel (Tier 2), never the typed Retractor Email.

    The GAS tested ``/gary|sophia|truesight/i`` against the ``Retractor Email`` line,
    which anyone can type. Here the authority is the verified signer: the submitter Edgar
    resolved from the signature, or the governor / sentinel flags the route wrote on this
    submission Telegram Chat Logs row (cols S / T).
    """
    if ctx.submitter is not None and ctx.submitter.is_governor:
        return True
    row = _chat_row(_s(ctx.intake.message_id) if ctx.intake else "")
    return (
        _s(_cell(row, CL_GOVERNOR)).upper() == "YES"
        or _s(_cell(row, CL_SENTINEL)).upper() == "TRUE"
    )


def gate_status(ctx: NativeContext, source: str) -> str:
    """The 3-tier permission gate (v1) of ``mrProcessMediaRetractionLocked_``.

    Tier 3 -- ``Retraction Source: sentinel``: the automated Sentinel channel.
    Tier 1 -- the submitter Edgar verified from the message signature. This replaces the
              GAS ``resolveContributorNameFromPublicSignature_`` lookup, which trusted the
              signature text without checking who sent the message.
              TODO(KAN-318): confirm ``ctx.submitter`` is populated ONLY when Edgar
              resolved the signer to a known contributor (KAN-311).
    Tier 2 -- :func:`authorized` (verified governor / sentinel flags).
    Otherwise ``PENDING_GOVERNOR``: recorded, nothing retracted.
    """
    if source == "sentinel":
        return PROCESSED
    if ctx.submitter is not None or authorized(ctx):
        return PROCESSED
    return PENDING_GOVERNOR


# --------------------------------------------------------------------------- plots tab


def _header_index(header: list, names: tuple) -> int:
    """``mrHeaderIndex_``: exact match first, then prefix match. 0-based, -1 if absent."""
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
class RetractionPlan:
    """What ``mrSoftInvalidate_`` would write, computed without touching the sheet."""

    row_found: bool = False
    plot_row: int | None = None
    header_cells: tuple = ()  # ((0-based col, header name), ...) written to row 1
    cells: tuple = ()  # ((0-based col, value), ...) written to the plot row
    invalidated: tuple = ()  # the URLs newly retracted by this run
    status_set: bool = False  # whether Status was set to needs_revision


def plan_media_retraction(
    plot_id: str, media_urls: tuple, header: list, rows: list
) -> RetractionPlan:
    """``mrSoftInvalidate_`` as a pure plan (no writes)."""
    if not plot_id or not header:
        return RetractionPlan()
    plot_col = _header_index(header, PLOT_ID_COLS)
    if plot_col == -1:
        return RetractionPlan()
    farm_col = _header_index(header, FARM_ID_COLS)

    key = _s(plot_id).lower()
    plot_row = None
    target: list = []
    for j, candidate in enumerate(rows):
        row_plot = _s(_cell(candidate, plot_col)).lower()
        row_farm = _s(_cell(candidate, farm_col)).lower() if farm_col >= 0 else ""
        # The GAS also matches on Farm ID, so a retraction addressed to a farm lands on
        # the first plot row of that farm.
        if row_plot == key or (farm_col >= 0 and row_farm == key):
            plot_row = j + 2  # 1-based sheet row (row 1 is the header)
            target = list(candidate)
            break
    if plot_row is None:
        return RetractionPlan()

    header_cells: list = []
    inv_col = _header_index(header, INVALIDATED_MEDIA_COLS)
    if inv_col == -1:
        inv_col = len(header)  # the next free column
        header_cells.append((inv_col, INVALIDATED_MEDIA_HEADER))

    existing = _s(_cell(target, inv_col))
    invalidated: list = []
    for url in media_urls:
        candidate_url = _s(url)
        if not candidate_url:
            continue
        if candidate_url in existing:  # GAS indexOf: substring, not exact membership
            continue
        existing = f"{existing}, {candidate_url}" if existing else candidate_url
        invalidated.append(candidate_url)

    cells: list = []
    if invalidated:
        cells.append((inv_col, existing))
    status_set = False
    media_col = _header_index(header, MEDIA_COLS)
    if media_col != -1 and not _s(_cell(target, media_col)):
        status_col = _header_index(header, STATUS_COLS)
        if status_col != -1:
            cells.append((status_col, NEEDS_REVISION))
            status_set = True
    return RetractionPlan(
        row_found=True,
        plot_row=plot_row,
        header_cells=tuple(header_cells),
        cells=tuple(cells),
        invalidated=tuple(invalidated),
        status_set=status_set,
    )


# --------------------------------------------------------------------------- tracking tab


def _tracking_rows() -> list:
    return sheets.get_values(SHEET_ID, f"{_q(TRACKING_TAB)}!A2:{TRACKING_LAST_COL}") or []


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
    media_urls: str,
    reason: str,
    retractor_email: str,
    source: str,
    status: str,
    timestamp: str,
) -> list:
    """The A:I tracking row, in MR_TRACKING_HEADERS order."""
    return [
        _text(update_id),
        _text(message_id),
        _text(plot_id),
        _text(media_urls),
        _text(reason),
        _text(retractor_email),
        source,
        status,
        timestamp,
    ]


# --------------------------------------------------------------------------- claim / release


def claim(meta: IntakeMeta) -> None:
    """Append the bare tracking row the GAS dedupes on, BEFORE the intake row exists."""
    message_id = _s(meta.message_id)
    if not message_id:
        raise NotApplicable("no message id to claim")
    parsed = parse(meta.text)
    if not parsed.plot_id or not parsed.media_urls or not parsed.reason:
        raise NotApplicable("missing Plot ID / Media URLs / Reason (Apps Script skips it too)")
    if any(_s(_cell(r, D_MESSAGE_ID)) == message_id for r in _tracking_rows()):
        raise NotApplicable(f"message id {message_id} is already on {TRACKING_TAB}")
    row = [""] * TRACKING_WIDTH
    row[D_MESSAGE_ID] = _text(message_id)
    row[D_STATUS] = CLAIMED
    sheets.append_row_raw(SHEET_ID, f"{_q(TRACKING_TAB)}!A:{TRACKING_LAST_COL}", row)


def _blank(row: int) -> None:
    sheets.batch_update(
        SHEET_ID,
        [
            {
                "range": f"{_q(TRACKING_TAB)}!A{row}:{TRACKING_LAST_COL}{row}",
                "values": [[""] * TRACKING_WIDTH],
            }
        ],
    )


def release(meta: IntakeMeta) -> None:
    """Blank OUR still-bare claim so Apps Script processes the event; never a result."""
    row = _bare_claim_row(_s(meta.message_id))
    if row is None:
        logger.info("media_retraction: no bare claim to release for %s", meta.message_id)
        return
    _blank(row)


def open_claims() -> list:
    """Message ids still carrying the claim marker."""
    return [
        _s(_cell(r, D_MESSAGE_ID))
        for r in _tracking_rows()
        if _s(_cell(r, D_STATUS)) == CLAIMED and _s(_cell(r, D_MESSAGE_ID))
    ]


# --------------------------------------------------------------------------- handle


def handle(ctx: NativeContext) -> dict:
    """One loop iteration of ``mrProcessMediaRetractionLocked_``.

    Everything it decides is computed first, without writing: the role gate, whether the
    plot row exists, and every cell that would change. Only in a live (non dry_run) run
    are the plot cells and the tracking row sent, together, in ONE batch_update.
    """
    parsed = parse(ctx.text)
    source = _s(parsed.retraction_source).lower()

    status = SKIPPED
    plan = RetractionPlan()
    if not parsed.plot_id or not parsed.media_urls or not parsed.reason:
        # mrProcessMediaRetractionLocked_ logs this and writes NO tracking row.
        logger.info("media_retraction: skipping (missing Plot ID / Media URLs / Reason)")
    else:
        status = gate_status(ctx, source)
        if status == PROCESSED:
            header, rows = read_plots()
            plan = plan_media_retraction(parsed.plot_id, parsed.media_urls, header, rows)
            if not plan.row_found:
                status = PLOT_NOT_FOUND

    result = {
        "flow": FLOW,
        "plot_id": parsed.plot_id,
        "media_urls": list(parsed.media_urls),
        "reason": parsed.reason,
        "retractor_email": parsed.retractor_email,
        "retraction_source": source,
        "status": status,
        "invalidated": list(plan.invalidated),
        "plot_row": plan.plot_row,
        "dry_run": ctx.dry_run,
    }
    if ctx.dry_run:
        return result
    if ctx.intake is None:
        raise RuntimeError("media_retraction: no intake meta -- nothing claimed to complete")
    message_id = _s(ctx.intake.message_id)
    audit_row = _claimed_row(message_id)
    if audit_row is None:
        raise RuntimeError(f"media_retraction: claimed row for {message_id} is gone")

    if status == SKIPPED:
        # The GAS writes no tracking row here either; do not leave a marker behind.
        _blank(audit_row)
        return result

    writes: list = []
    if plan.row_found:
        dest = plan.plot_row
        for col, name in plan.header_cells:
            writes.append(
                {
                    "range": f"{_q(PLOTS_TAB)}!{_col_letter(col)}1",
                    "values": [[_text(name)]],
                }
            )
        for col, value in plan.cells:
            writes.append(
                {
                    "range": f"{_q(PLOTS_TAB)}!{_col_letter(col)}{dest}",
                    "values": [[_text(value)]],
                }
            )
    # FILL our claim row -- the write that turns the bare marker into the audit row.
    writes.append(
        {
            "range": f"{_q(TRACKING_TAB)}!A{audit_row}:{TRACKING_LAST_COL}{audit_row}",
            "values": [
                tracking_row(
                    _s(ctx.intake.update_id),
                    message_id,
                    parsed.plot_id,
                    ", ".join(parsed.media_urls),
                    parsed.reason,
                    parsed.retractor_email,
                    source,
                    status,
                    _now(),
                )
            ],
        }
    )
    sheets.batch_update(SHEET_ID, writes)
    logger.info(
        "media_retraction: %s plot=%s msg_id=%s invalidated=%d source=%s",
        status,
        parsed.plot_id,
        message_id,
        len(plan.invalidated),
        source or "unknown",
    )
    return result


def dedupe_key(text: str) -> str:
    """A stable non-PII id for the shadow log: the Plot ID this submission targets."""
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
