#!/usr/bin/env python3
"""[KAN-318] [FARM BOUNDARY EVIDENCE EVENT] native port.

Python port of ``processFarmBoundaryEvidenceFromTelegramChatLogs`` in tokenomics
``google_app_scripts/1UrBgqLnnQc6PV4-gMIDh2SYwWu62wTdSrV30xk9q_eVr2UdoxdzXN38v/
process_farm_boundary_evidence.gs`` (381 lines; line numbers below are that file), for
the one submission Edgar just received.

What Apps Script does for one event
===================================
1. The cron scans ``Telegram Chat Logs`` for rows carrying the marker and dedupes on the
   intake row's **column D = Telegram Message ID** (the VALUE) against the set of message
   ids already present in **column B (Telegram Message ID) of the ``Farm Boundary
   Evidence`` tracking tab** -- ``getProcessedFarmBoundaryMessageIds_`` (:127) reads
   ``getRange(2, 1, lastRow - 1, 2)`` and keeps ``data[i][1]``. So the tracking tab is the
   ONLY dedupe gate, and it is a DESTINATION-tab gate.
2. ``extractFarmBoundaryEvidenceInfo_`` (:68) label-grabs the body. A missing ``Farm Name``
   or an empty ``Media URLs`` list is a silent skip (:299) that writes NO tracking row. An
   off-vocabulary ``Plot Type`` is a WARN only (:92) -- the value passes through verbatim.
   ``Is New Farm`` is ``true`` for ``true``/``yes``.
3. ``fbeUpsertFarm_`` (:176) looks for an existing ``SunMint Plots`` row (exact Plot ID,
   then the farm slug as a dedup hint) and either UPDATES ``boundary authority`` /
   ``plot type`` -- only when the submission carried them -- or appends a PLOT-FIRST row:
   Plot ID = submitted or ``fbeNextPlotId_`` (``PL-001`` ...), Plot Name = the farm name,
   Status = ``proposed``, Boundary Authority = submitted or ``approx``, Plot Type only
   when submitted. **Farm ID is intentionally left EMPTY on create** (the slug is a dedup
   hint only, never written).
4. One ``Farm Boundary Evidence`` row A:O records the outcome with Status ``PROCESSED``
   and ``Is New Farm`` = the create flag.

Cron coexistence -- the claim
=============================
:func:`claim` appends a BARE tracking row carrying the message id in col B (and the claim
status in col N) before the intake row exists, so the Apps Script cron's
``getProcessedFarmBoundaryMessageIds_`` set already contains it and the cron skips the
event. :func:`handle` FILLS that same row in ONE batch_update; :func:`release` blanks it
only while it is still a bare claim, which hands the event back to Apps Script unchanged.

Deliberate differences from Apps Script
=======================================
* A missing tracking tab is an error, never a silently created one (:273 inserts it).
* Any string Sheets would read as a formula is written as text.
* ``resolveContributorNameFromPublicSignature_`` (a TGM-shared helper) is NOT re-resolved
  here: the contributor name Edgar already authenticated from the signature
  (``ctx.intake.contributor_name``) is what goes into col M.
* ``pingPlotsIndexRebuild_`` (:363) is ported as :func:`ping_plots_index_rebuild`, using
  ``DAO_PROTOCOL_GITHUB_PAT``: once Edgar handles an event the Apps Script never runs.
* Plot matching is ``fbeUpsertFarm_`` verbatim. Because a created plot leaves Farm ID
  empty, a repeat submission for the same plot-first farm creates another plot unless it
  carries the Plot ID -- the GAS does the same (follow-up FB-1, not changed here).
* Media URLs are passed through unchanged (no base64 mirror in v1), as in the GAS.
* A skipped event blanks its own bare claim row: the GAS writes no tracking row for it
  either, so leaving a marker behind would only poison the dedupe set.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

import requests

from ..sheets import base as sheets
from .base import FlowSpec, IntakeMeta, NativeContext, NotApplicable, register

logger = logging.getLogger("dao_protocol.native.farm_boundary")

FLOW = "farm_boundary"
TAG = "[FARM BOUNDARY EVIDENCE EVENT]"
GAS_ACTION = "processFarmBoundaryEvidenceFromTelegramChatLogs"

# FBE_SHEET_ID in the GAS (:48). The GAS reached the tracking tab through SOURCE_SHEET_URL
# (Telegram Chat Logs, :266) and the plots tab through FBE_SHEET_ID; those resolve to the
# same workbook -- the ops spreadsheet -- so every read and write below uses this one id.
SHEET_ID = "1qbZZhf-_7xzmDTriaJVWj6OZshyQsFkdsAV8-pyzASQ"
TRACKING_TAB = "Farm Boundary Evidence"
PLOTS_TAB = "SunMint Plots"

# FBE_TRACKING_HEADERS (:15), columns A:O.
TRACKING_HEADERS = (
    "Telegram Update ID",
    "Telegram Message ID",
    "Farm Name",
    "Plot ID",
    "Boundary Type",
    "Plot Type",
    "Media URLs",
    "Extracted GPS",
    "Area (ha)",
    "Is New Farm",
    "Submission Source",
    "Farmer Signature",
    "Contributor Name",
    "Status",
    "Processed Timestamp",
)
TRACKING_WIDTH = len(TRACKING_HEADERS)
# Col B -- the column getProcessedFarmBoundaryMessageIds_ actually dedupes on (:131).
D_MESSAGE_ID = 1
# Col N -- Status.
D_STATUS = 13

CLAIMED = "EDGAR CLAIMED"
PROCESSED = "PROCESSED"
SKIPPED = "SKIPPED"
# fbeUpsertFarm_ returned no plot (name slugs to nothing, or an empty plots tab): the
# tracking row is still written, carrying the submitted plot id.
NO_PLOT = "NO_PLOT"
CREATED = "CREATED"
UPDATED = "UPDATED"

# FBE_VALID_PLOT_TYPES (:35).
VALID_PLOT_TYPES = (
    "restoration",
    "mature",
    "maturing",
    "enrichment",
    "research",
    "nursery",
    "infrastructure",
)

# fbeUpsertFarm_ header lists, verbatim (:220-252).
PLOT_ID_COLS = ("plot id", "plot")
FARM_ID_COLS = ("farm id", "farm")
NAME_COLS = ("plot name", "name", "site name")
AUTHORITY_COLS = ("boundary authority", "authority")
PLOT_TYPE_COLS = ("plot type",)
STATUS_COLS = ("status",)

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

_DASH_RE = re.compile(r"[\u2010\u2011\u2012\u2013\u2014\u2015\u2212]")


def normalize(message: str) -> str:
    """``normalizeFarmBoundaryEvidenceMessage_`` (:55)."""
    m = str(message or "").replace("\r\n", "\n").replace("\r", "\n")
    m = _DASH_RE.sub("-", m)
    return m.replace("\u00a0", " ")


@dataclass(frozen=True)
class Parsed:
    farm_name: str = ""
    plot_id: str = ""
    boundary_type: str = ""
    plot_type: str = ""
    media_urls: tuple = ()
    extracted_gps: str = ""
    area_ha: str = ""
    is_new_farm: bool = False
    submission_source: str = ""
    public_signature: str = ""
    request_transaction_id: str = ""
    plot_type_warning: str = ""


def _grab(message: str, label: str) -> str:
    """The GAS ``grab`` closure: ``-\\s+<label>:[ \\t]*([^\\n]+)``, case-insensitive."""
    pattern = r"-\s+" + re.escape(label) + r":[ \t]*([^\n]+)"
    match = re.search(pattern, message, re.IGNORECASE)
    return match.group(1).strip() if match else ""


def parse(text: str) -> Parsed:
    """``extractFarmBoundaryEvidenceInfo_`` (:68), field for field."""
    m = normalize(text)
    farm_name = _grab(m, "Farm Name")
    plot_id = _grab(m, "Plot ID")
    boundary_type = _grab(m, "Boundary Type")
    plot_type = _grab(m, "Plot Type")

    warning = ""
    if not plot_type:
        warning = 'MISSING required Plot Type for farm "%s" - expected one of: %s' % (
            farm_name,
            "|".join(VALID_PLOT_TYPES),
        )
    elif plot_type.lower() not in VALID_PLOT_TYPES:
        warning = 'off-vocabulary Plot Type "%s" for farm "%s" (expected one of: %s)' % (
            plot_type,
            farm_name,
            "|".join(VALID_PLOT_TYPES),
        )

    media_raw = _grab(m, "Media URLs")
    media = tuple(u.strip() for u in media_raw.split(",") if u.strip()) if media_raw else ()

    new_farm_raw = _grab(m, "Is New Farm").lower()
    sig = re.search(r"My Digital Signature:\s*([^\n]+)", m, re.IGNORECASE)
    tx = re.search(r"Request Transaction ID:\s*([^\n]+)", m, re.IGNORECASE)
    return Parsed(
        farm_name=farm_name,
        plot_id=plot_id,
        boundary_type=boundary_type,
        plot_type=plot_type,
        media_urls=media,
        extracted_gps=_grab(m, "Extracted GPS"),
        area_ha=_grab(m, "Area (ha)"),
        is_new_farm=new_farm_raw in ("true", "yes"),
        submission_source=_grab(m, "Submission Source"),
        public_signature=sig.group(1).strip() if sig else "",
        request_transaction_id=tx.group(1).strip() if tx else "",
        plot_type_warning=warning,
    )


# --------------------------------------------------------------------------- SunMint Plots


def farm_slug(name: str) -> str:
    """``fbeFarmSlug_`` (:155): lowercase, spaces to dashes, then keep [a-z0-9-] only."""
    s = str(name or "").strip().lower()
    s = re.sub(r"\s+", "-", s)
    return re.sub(r"[^a-z0-9\-]", "", s)


def header_index(header: list, names: tuple) -> int:
    """``fbeHeaderIndex_`` (:160): case-folded exact match first, then prefix match."""
    hl = [_s(h).lower() for h in header]
    for name in names:
        if name in hl:
            return hl.index(name)
    for name in names:
        for c, h in enumerate(hl):
            if h and h.startswith(name):
                return c
    return -1


@dataclass(frozen=True)
class Plots:
    """One read of the ``SunMint Plots`` tab. ``rows`` includes the header row."""

    header: list
    rows: list

    @property
    def plot_col(self) -> int:
        """``plotCol``, falling back to col A as the GAS does."""
        col = header_index(self.header, PLOT_ID_COLS)
        return col if col >= 0 else 0

    @property
    def farm_col(self) -> int:
        """``farmCol``, falling back to col B as the GAS does."""
        col = header_index(self.header, FARM_ID_COLS)
        return col if col >= 0 else 1

    @property
    def next_row(self) -> int:
        """The 1-based sheet row an ``appendRow`` would land on."""
        return len(self.rows) + 1


def read_plots() -> Plots:
    rows = sheets.get_values(SHEET_ID, f"{_q(PLOTS_TAB)}!A1:ZZ") or []
    header = list(rows[0]) if rows else []
    return Plots(header=header, rows=[list(r) for r in rows])


def next_plot_id(plots: Plots) -> str:
    """``fbeNextPlotId_`` (:180): ``PL-<nnn>``, highest numeric suffix in col A + 1."""
    highest = 0
    for row in plots.rows[1:]:
        match = re.match(r"^PL-(\d+)$", _s(_cell(row, 0)), re.IGNORECASE)
        if match:
            highest = max(highest, int(match.group(1)))
    return "PL-" + str(highest + 1).zfill(3)


@dataclass
class Plan:
    outcome: str = ""
    plot_row: int | None = None
    plot_id: str = ""
    created: bool = False
    skip: str = ""
    # Update path: [(0-based col index, value)] written onto the matched row.
    plot_cells: list = field(default_factory=list)
    # Create path: the full-width row to append (PLOT-FIRST).
    new_plot_row: list = field(default_factory=list)
    plot_type_warning: str = ""


def plan_for(parsed: Parsed, plots: Plots) -> Plan:
    """``fbeUpsertFarm_`` (:176) -- find the row to update, or prepare a create."""
    if not parsed.farm_name or not parsed.media_urls:
        return Plan(
            outcome=SKIPPED,
            skip="missing Farm Name" if not parsed.farm_name else "no Media URLs",
            plot_type_warning=parsed.plot_type_warning,
        )

    if not plots.rows:
        # :218 -- data.length === 0
        return Plan(
            outcome=NO_PLOT, plot_id=parsed.plot_id, plot_type_warning=parsed.plot_type_warning
        )
    header = plots.header
    plot_col = plots.plot_col
    farm_col = plots.farm_col
    name_col = header_index(header, NAME_COLS)
    slug = farm_slug(parsed.farm_name)
    if not slug:
        # fbeUpsertFarm_ :206 -- a name that slugs to nothing upserts nothing; the GAS
        # still appends the tracking row, with no plot id.
        return Plan(
            outcome=NO_PLOT, plot_id=parsed.plot_id, plot_type_warning=parsed.plot_type_warning
        )
    wanted_plot = parsed.plot_id.strip()

    # :226-230 -- match key is the submitted plot id, else the farm slug; a row matches
    # when its raw plot id OR its raw farm id (lower-cased, NOT re-slugged) equals it.
    match_key = wanted_plot.lower() if wanted_plot else slug
    match_row = None
    for i, row in enumerate(plots.rows[1:], start=2):
        row_plot = _s(_cell(row, plot_col)).lower()
        row_farm = _s(_cell(row, farm_col)).lower()
        if row_plot == match_key or row_farm == match_key:
            match_row = i
            break

    if match_row is not None:
        existing_id = _s(_cell(plots.rows[match_row - 1], plot_col))
        cells: list = []
        # The update path writes the submitted evidence grade + role when carried (:202-206).
        authority_col = header_index(header, AUTHORITY_COLS)
        if authority_col >= 0 and parsed.boundary_type:
            cells.append((authority_col, parsed.boundary_type))
        plot_type_col = header_index(header, PLOT_TYPE_COLS)
        if plot_type_col >= 0 and parsed.plot_type:
            cells.append((plot_type_col, parsed.plot_type))
        return Plan(
            outcome=UPDATED,
            plot_row=match_row,
            plot_id=existing_id or wanted_plot,
            created=False,
            plot_cells=cells,
            plot_type_warning=parsed.plot_type_warning,
        )

    # Create (PLOT-FIRST): auto-generate a Plot ID, leave Farm ID EMPTY -- the farm link is
    # governor backfill (plans/SUNMINT_PLOT_FIRST_MODEL.md). Plot Name = the typed text.
    resolved_plot_id = wanted_plot or next_plot_id(plots)
    width = max(len(header), plot_col + 1)
    new_row = [""] * width
    new_row[plot_col] = resolved_plot_id
    if 0 <= name_col < width and not new_row[name_col]:
        new_row[name_col] = parsed.farm_name
    status_col = header_index(header, STATUS_COLS)
    if 0 <= status_col < width:
        new_row[status_col] = "proposed"
    authority_col = header_index(header, AUTHORITY_COLS)
    if 0 <= authority_col < width:
        new_row[authority_col] = parsed.boundary_type or "approx"
    # plot_type is written ONLY when the submission carried it; never auto-guessed.
    plot_type_col = header_index(header, PLOT_TYPE_COLS)
    if 0 <= plot_type_col < width and parsed.plot_type:
        new_row[plot_type_col] = parsed.plot_type
    return Plan(
        outcome=CREATED,
        plot_row=None,
        plot_id=resolved_plot_id,
        created=True,
        new_plot_row=[_text(v) for v in new_row],
        plot_type_warning=parsed.plot_type_warning,
    )


# --------------------------------------------------------------------------- tracking tab


def tracking_row(
    parsed: Parsed,
    update_id: str,
    message_id: str,
    contributor_name: str,
    plot_id: str,
    created: bool,
    processed_at: str,
) -> list:
    """The A:O row the GAS appends (:309)."""
    return [
        _text(update_id),
        _text(message_id),
        _text(parsed.farm_name),
        _text(plot_id),
        _text(parsed.boundary_type or "approx"),
        _text(parsed.plot_type),
        _text(", ".join(parsed.media_urls)),
        _text(parsed.extracted_gps),
        _text(parsed.area_ha),
        "true" if created else "false",
        _text(parsed.submission_source or "web"),
        _text(parsed.public_signature),
        _text(contributor_name),
        PROCESSED,
        processed_at,
    ]


def _tracking_rows() -> list:
    return sheets.get_values(SHEET_ID, f"{_q(TRACKING_TAB)}!A2:O") or []


def _claimed_row(message_id: str) -> int | None:
    """Sheet row of OUR claim for ``message_id`` (the last one, if ever two)."""
    rows = _tracking_rows()
    for i in range(len(rows) - 1, -1, -1):
        row = rows[i]
        if _s(_cell(row, D_MESSAGE_ID)) == message_id and _s(_cell(row, D_STATUS)) == CLAIMED:
            return i + 2
    return None


def _bare_claim_row(message_id: str) -> int | None:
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
    sheets.append_row_raw(SHEET_ID, f"{_q(TRACKING_TAB)}!A:O", row)


def _blank(row: int) -> None:
    sheets.batch_update(
        SHEET_ID,
        [
            {
                "range": f"{_q(TRACKING_TAB)}!A{row}:O{row}",
                "values": [[""] * TRACKING_WIDTH],
            }
        ],
    )


def release(meta: IntakeMeta) -> None:
    """Blank OUR still-bare claim so Apps Script processes the event; never a result."""
    row = _bare_claim_row(_s(meta.message_id))
    if row is None:
        logger.info("farm_boundary: no bare claim to release for %s", meta.message_id)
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


def handle(ctx: NativeContext) -> Plan:
    """Upsert the farm/plot row, then fill the claimed tracking row in ONE batch_update."""
    parsed = parse(ctx.text)
    if parsed.plot_type_warning:
        logger.warning("farm_boundary: %s", parsed.plot_type_warning)
    plots = read_plots()
    plan = plan_for(parsed, plots)
    if ctx.dry_run:
        return plan
    if ctx.intake is None:
        raise RuntimeError("farm_boundary: no intake meta -- nothing claimed to complete")
    message_id = _s(ctx.intake.message_id)
    audit_row = _claimed_row(message_id)
    if audit_row is None:
        raise RuntimeError(f"farm_boundary: claimed row for {message_id} is gone")

    if plan.outcome == SKIPPED:
        # The GAS writes no tracking row here either (:299); do not leave a marker behind.
        logger.info("farm_boundary: skipping %s -- %s", message_id, plan.skip)
        _blank(audit_row)
        return plan

    writes: list = []
    if plan.outcome == NO_PLOT:
        pass
    elif plan.created:
        dest = plots.next_row
        width = len(plan.new_plot_row)
        writes.append(
            {
                "range": (f"{_q(PLOTS_TAB)}!A{dest}:{_col_letter(max(width - 1, 0))}{dest}"),
                "values": [plan.new_plot_row],
            }
        )
    else:
        for col, value in plan.plot_cells:
            writes.append(
                {
                    "range": f"{_q(PLOTS_TAB)}!{_col_letter(col)}{plan.plot_row}",
                    "values": [[_text(value)]],
                }
            )
    # FILL our claim row -- the write that turns the bare marker into the audit row.
    writes.append(
        {
            "range": f"{_q(TRACKING_TAB)}!A{audit_row}:O{audit_row}",
            "values": [
                tracking_row(
                    parsed,
                    _s(ctx.intake.update_id),
                    message_id,
                    _s(ctx.intake.contributor_name),
                    plan.plot_id,
                    plan.created,
                    _now(),
                )
            ],
        }
    )
    sheets.batch_update(SHEET_ID, writes)
    if plan.created:
        ping_plots_index_rebuild()
    logger.info(
        "farm_boundary: %s farm=%s plot=%s%s msg_id=%s",
        plan.outcome,
        parsed.farm_name,
        plan.plot_id,
        " (NEW PLOT CREATED)" if plan.created else "",
        message_id,
    )
    return plan


def ping_plots_index_rebuild() -> bool:
    """``pingPlotsIndexRebuild_`` (:363) -- best effort, never raises.

    Once Edgar handles the event the Apps Script never runs, so this dispatch has to
    live here or plots/index.geojson would stop rebuilding after a new plot.
    """
    token = (os.environ.get(GITHUB_PAT_ENV) or "").strip()
    if not token:
        logger.info("farm_boundary: ping skipped -- %s not set", GITHUB_PAT_ENV)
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
        logger.warning("farm_boundary: plots-index-rebuild ping failed", exc_info=True)
        return False
    logger.info("farm_boundary: ping plots-index-rebuild -> %s", resp.status_code)
    return resp.status_code in (202, 204)


def dedupe_key(text: str) -> str:
    """A stable non-PII id for the shadow log: the signed Request Transaction ID."""
    m = re.search(r"Request Transaction ID:\s*(\S+)", text or "")
    return m.group(1) if m else ""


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
