r"""KAN-318 -- [TREE GROWTH MONITORING EVENT] (native, in Edgar).

Port of ``processTreeGrowthMonitoringFromTelegramChatLogs`` from
``google_app_scripts/agroverse_qr_codes/process_tree_growth_monitoring.gs``
(TrueSightDAO/tokenomics) -- the cron-fallback half of the tree-growth monitoring
loop (agentic_ai_context/plans/SUNMINT_MONITOR_TREE_GROWTH_PLAN.md, P1d).

What the GAS does, and this module reproduces
=============================================
1. ``extractTreeGrowthMonitoringInfo_`` (:100) label-grabs the event body:
   ``Tree ID``, ``Species``, ``DBH (cm)``, ``Latitude``, ``Longitude``,
   ``Measured At``, ``Close-up Photo URL``, ``Context Photo URL``,
   ``Analysis Commit URL``, plus ``My Digital Signature`` and
   ``Request Transaction ID``.
2. A body missing ``Tree ID`` or ``DBH (cm)`` is skipped and writes NO row (:309).
3. Two server-side gates, the mirror of the client UX -- the truth lives here (:316):
   a. the tree row resolved from ``SunMint Tree Planting`` must not be ``INVALID``
      (``tgmFindSunMintTreeRow_`` :230 matches the Linked QR Code in col R, else the
      Telegram Message ID in col D);
   b. a NON-operator must be within ``TGM_PROXIMITY_LIMIT_KM`` (200 m) of the tree
      (``tgmHaversineKm_`` :219). Governors and sentinels are exempt (:256).
4. One ``Tree Growth Measurements`` row A:R is appended (:342) with Status
   ``PROCESSED``. AGB (kg), CO2e (kg) and Analysis SHA-256 stay EMPTY -- the sunmint
   repo's PM002 analysis fills those, not this flow.
5. NO ledger booking (plan decision 3): monitoring data accumulates as the
   monitoring record; only a future [CARBON CREDIT ISSUANCE EVENT] books value.

Cron coexistence -- the claim
=============================
:func:`claim` appends a BARE tracking row carrying the message id in col B and the
claim status in col Q *before* the intake row exists, so the Apps Script cron's
``getProcessedGrowthMessageIds_`` set (:141) already contains it and the cron skips
the event. :func:`handle` FILLS that same row in ONE batch_update; :func:`release`
blanks it only while it is still a bare claim, which hands the event back to Apps
Script unchanged.

Deliberate differences from Apps Script
=======================================
* ``LockService.getScriptLock()`` (:266) has no analogue here: the runner runs one
  flow at a time and the claim row is the dedupe guard.
* A missing tracking tab is an error, never a silently created one (the GAS
  ``insertSheet``s it at :289 and appends the headers).
* Any string Sheets would read as a formula is written as text.
* ``resolveContributorNameFromPublicSignature_`` (:144) is NOT re-resolved: the
  contributor name Edgar already authenticated from the signature
  (``ctx.intake.contributor_name``) is what goes into col P. The body's signature
  blob is still carried verbatim in col O, for audit only.
* ``tgmIsOperator_`` (:256) is a NAME lookup over text the submitter controls
  (``isGovernorByName_`` || ``isSentinelByName_``). It is ported as a VERIFIED check
  -- the Telegram Chat Logs row's col S (governor YES) / col T (sentinel TRUE) --
  never a typed name or email from the event body. See :func:`is_operator`.
* ``_grab`` uses ``:[ \t]*`` rather than the GAS ``:\s*``, so an empty label cannot
  swallow the following line (the farm_boundary precedent).
* A skipped event blanks its own bare claim row: the GAS writes no tracking row for a
  skip either, so leaving a marker behind would only poison the dedupe set.

Follow-ups (parity kept)
=======================
* The GAS file header mentions a per-tree JSON measurement history and a photo mirror
  (``mirrorPhotoToGithub_``); the cron body calls neither, so neither is ported here.
* An event Apps Script would skip for a missing Tree ID or DBH is refused at claim
  time, so it never leaves a marker row.
"""

from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

from ..sheets import base as sheets
from .base import FlowSpec, IntakeMeta, NativeContext, NotApplicable, register

logger = logging.getLogger("dao_protocol.native.tree_growth")

FLOW = "tree_growth"
TAG = "[TREE GROWTH MONITORING EVENT]"
GAS_ACTION = "processTreeGrowthMonitoringFromTelegramChatLogs"

# The workbook SOURCE_SHEET_URL opens (Telegram Chat Logs), as in farm_boundary.
SHEET_ID = "1qbZZhf-_7xzmDTriaJVWj6OZshyQsFkdsAV8-pyzASQ"
TRACKING_TAB = "Tree Growth Measurements"
SUNMINT_TAB = "SunMint Tree Planting"
CHAT_LOGS_TAB = "Telegram Chat Logs"

# TGM_TRACKING_HEADERS (:28), columns A:R.
TRACKING_HEADERS = (
    "Telegram Update ID",
    "Telegram Message ID",
    "Tree ID (QR Code)",
    "Species",
    "DBH (cm)",
    "AGB (kg)",
    "CO2e (kg)",
    "Latitude",
    "Longitude",
    "Measured At",
    "Close-up Photo URL",
    "Context Photo URL",
    "Analysis Commit URL",
    "Analysis SHA-256",
    "Farmer Signature",
    "Contributor Name",
    "Status",
    "Processed Timestamp",
)
TRACKING_WIDTH = len(TRACKING_HEADERS)
# Col B -- the column getProcessedGrowthMessageIds_ actually dedupes on (:141).
D_MESSAGE_ID = 1
# Col Q -- Status.
D_STATUS = 16

CLAIMED = "EDGAR CLAIMED"
PROCESSED = "PROCESSED"
SKIPPED = "SKIPPED"

# TGM_SUNMINT_* (:52-58).
SUNMINT_QR_COL = 17  # col R -- linked QR code, written by process_tree_planting_link
SUNMINT_MSGID_COL = 3  # col D -- Telegram Message ID
SUNMINT_SPECIES_COL = 13  # col N
SUNMINT_LAT_COL = 10  # col K
SUNMINT_LNG_COL = 11  # col L
SUNMINT_STATUS_COL = 12  # col M
PROXIMITY_LIMIT_KM = 0.2  # 200 m server-side gate (governors/sentinels exempt)

# Verified authority columns on the Telegram Chat Logs row (never a typed email).
CHAT_MSGID_COL = 3  # col D -- Telegram Message ID
CHAT_GOVERNOR_COL = 18  # col S -- governor YES
CHAT_SENTINEL_COL = 19  # col T -- sentinel TRUE


def _q(tab: str) -> str:
    return sheets.quoted_prefix(tab)


def _cell(row: list, idx: int) -> object:
    return row[idx] if 0 <= idx < len(row) and row[idx] is not None else ""


def _s(value: object) -> str:
    return str(value if value is not None else "").strip()


_NUMBER_RE = re.compile(r"^[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?$")


def _text(value: object) -> object:
    """A string Sheets would read as a formula is written as text.

    A plain number (a negative latitude, say) is left alone, so it lands as the number
    the GAS ``appendRow`` writes, never as apostrophe-prefixed text.
    """
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@") and not _NUMBER_RE.match(value):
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
    """``normalizeTreeGrowthMonitoringMessage_`` (:73) -- BOM, CRLF, dashes, NBSP."""
    m = str(message or "").lstrip("\ufeff")
    m = m.replace("\r\n", "\n").replace("\r", "\n")
    m = _DASH_RE.sub("-", m)
    return m.replace("\u00a0", " ")


@dataclass(frozen=True)
class Parsed:
    tree_id: str = ""
    species: str = ""
    dbh: str = ""
    latitude: str = ""
    longitude: str = ""
    measured_at: str = ""
    closeup_url: str = ""
    context_url: str = ""
    analysis_url: str = ""
    public_signature: str = ""
    request_transaction_id: str = ""


def _grab(message: str, label: str) -> str:
    r"""The GAS ``grab`` closure (:103): ``-\s+<label>:[ \t]*([^\n]+)``, ignore-case."""
    pattern = r"-\s+" + re.escape(label) + r":[ \t]*([^\n]+)"
    match = re.search(pattern, message, re.IGNORECASE)
    return match.group(1).strip() if match else ""


def parse(text: str) -> Parsed:
    """``extractTreeGrowthMonitoringInfo_`` (:100), field for field."""
    m = normalize(text)
    sig = re.search(r"My Digital Signature:\s*([^\n]+)", m, re.IGNORECASE)
    tx = re.search(r"Request Transaction ID:\s*([^\n]+)", m, re.IGNORECASE)
    return Parsed(
        tree_id=_grab(m, "Tree ID"),
        species=_grab(m, "Species"),
        dbh=_grab(m, "DBH (cm)"),
        latitude=_grab(m, "Latitude"),
        longitude=_grab(m, "Longitude"),
        measured_at=_grab(m, "Measured At"),
        closeup_url=_grab(m, "Close-up Photo URL"),
        context_url=_grab(m, "Context Photo URL"),
        analysis_url=_grab(m, "Analysis Commit URL"),
        public_signature=sig.group(1).strip() if sig else "",
        request_transaction_id=tx.group(1).strip() if tx else "",
    )


def _num(value: object) -> float | None:
    """``parseFloat`` for the proximity gate: None when the value is not a number."""
    try:
        return float(_s(value))
    except (TypeError, ValueError):
        return None


# --------------------------------------------------------------------------- proximity

EARTH_RADIUS_KM = 6371


def haversine_km(lat1: float, lng1: float, lat2: float, lng2: float) -> float:
    """``tgmHaversineKm_`` (:219) -- great-circle distance in km."""
    d_lat = math.radians(lat2 - lat1)
    d_lng = math.radians(lng2 - lng1)
    a = math.sin(d_lat / 2) ** 2 + (
        math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(d_lng / 2) ** 2
    )
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(a))


# --------------------------------------------------------------------------- SunMint tree


@dataclass(frozen=True)
class TreeRef:
    """One ``SunMint Tree Planting`` row, as ``tgmFindSunMintTreeRow_`` returns it."""

    row: int
    lat: float | None
    lng: float | None
    status: str
    species: str = ""


def read_sunmint_trees() -> list:
    rows = sheets.get_values(SHEET_ID, f"{_q(SUNMINT_TAB)}!A1:ZZ") or []
    return [list(r) for r in rows]


def find_tree(tree_id: str, rows: list) -> TreeRef | None:
    """``tgmFindSunMintTreeRow_`` (:230): exact match on col R (QR), else col D (msg id)."""
    wanted = _s(tree_id)
    if not wanted:
        return None
    for i, row in enumerate(rows[1:], start=2):
        qr = _s(_cell(row, SUNMINT_QR_COL))
        msg_id = _s(_cell(row, SUNMINT_MSGID_COL))
        if qr == wanted or msg_id == wanted:
            return TreeRef(
                row=i,
                lat=_num(_cell(row, SUNMINT_LAT_COL)),
                lng=_num(_cell(row, SUNMINT_LNG_COL)),
                status=_s(_cell(row, SUNMINT_STATUS_COL)).upper(),
                species=_s(_cell(row, SUNMINT_SPECIES_COL)),
            )
    return None


# --------------------------------------------------------------------------- authority


def chat_log_authority(message_id: str) -> tuple:
    """(governor, sentinel) flags for this message id, from Telegram Chat Logs S / T."""
    wanted = _s(message_id)
    if not wanted:
        return False, False
    rows = sheets.get_values(SHEET_ID, f"{_q(CHAT_LOGS_TAB)}!A2:U") or []
    for i in range(len(rows) - 1, -1, -1):
        row = rows[i]
        if _s(_cell(row, CHAT_MSGID_COL)) != wanted:
            continue
        governor = _s(_cell(row, CHAT_GOVERNOR_COL)).upper()
        sentinel = _s(_cell(row, CHAT_SENTINEL_COL)).upper()
        return governor in ("YES", "TRUE", "1"), sentinel in ("TRUE", "YES", "1")
    return False, False


def is_operator(ctx: NativeContext) -> bool:
    """``tgmIsOperator_`` (:256) -- governor/sentinel, exempt from the proximity gate.

    The GAS asks ``isGovernorByName_``/``isSentinelByName_`` with a name resolved from
    the body's signature text. Here only a VERIFIED signer counts: ``ctx.submitter``
    as a governor, or the col S (governor YES) / col T (sentinel TRUE) flags the route
    wrote on this submission's Telegram Chat Logs row.
    """
    if ctx.submitter is not None and ctx.submitter.is_governor:
        return True
    message_id = _s(ctx.intake.message_id) if ctx.intake is not None else ""
    governor, sentinel = chat_log_authority(message_id)
    return governor or sentinel


# --------------------------------------------------------------------------- plan / gates


@dataclass
class Plan:
    outcome: str = ""
    tree_id: str = ""
    skip: str = ""
    operator: bool = False
    distance_km: float | None = None
    tree_status: str = ""
    tree_row: int | None = None
    tracking: list = field(default_factory=list)


def plan_for(parsed: Parsed, tree: TreeRef | None, operator: bool) -> Plan:
    """The GAS gates in order (:309 INVALID tree, :316 200 m proximity)."""
    base = Plan(
        tree_id=parsed.tree_id,
        operator=operator,
        tree_status=tree.status if tree else "",
        tree_row=tree.row if tree else None,
    )
    if not parsed.tree_id or not parsed.dbh:
        base.outcome = SKIPPED
        base.skip = "missing Tree ID" if not parsed.tree_id else "missing DBH (cm)"
        return base
    if tree is not None and tree.status == "INVALID":
        base.outcome = SKIPPED
        base.skip = "tree INVALID"
        return base
    if not operator and tree is not None and tree.lat is not None and tree.lng is not None:
        lat = _num(parsed.latitude)
        lng = _num(parsed.longitude)
        if lat is not None and lng is not None:
            base.distance_km = haversine_km(lat, lng, tree.lat, tree.lng)
            if base.distance_km > PROXIMITY_LIMIT_KM:
                base.outcome = SKIPPED
                base.skip = f"TOO FAR ({base.distance_km:.3f} km > {PROXIMITY_LIMIT_KM} km)"
                return base
    base.outcome = PROCESSED
    return base


# --------------------------------------------------------------------------- tracking tab


def tracking_row(
    parsed: Parsed,
    update_id: str,
    message_id: str,
    contributor_name: str,
    processed_at: str,
) -> list:
    """The A:R row the GAS appends (:342). AGB / CO2e / Analysis SHA-256 stay empty."""
    return [
        _text(update_id),
        _text(message_id),
        _text(parsed.tree_id),
        _text(parsed.species),
        _text(parsed.dbh),
        "",
        "",
        _text(parsed.latitude),
        _text(parsed.longitude),
        _text(parsed.measured_at),
        _text(parsed.closeup_url),
        _text(parsed.context_url),
        _text(parsed.analysis_url),
        "",
        _text(parsed.public_signature),
        _text(contributor_name),
        PROCESSED,
        processed_at,
    ]


def _tracking_rows() -> list:
    return sheets.get_values(SHEET_ID, f"{_q(TRACKING_TAB)}!A2:R") or []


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
    parsed = parse(meta.text)
    if not parsed.tree_id or not parsed.dbh:
        raise NotApplicable("missing Tree ID / DBH (Apps Script skips it too)")
    if any(_s(_cell(r, D_MESSAGE_ID)) == message_id for r in _tracking_rows()):
        raise NotApplicable(f"message id {message_id} is already on {TRACKING_TAB}")
    row = [""] * TRACKING_WIDTH
    row[D_MESSAGE_ID] = _text(message_id)
    row[D_STATUS] = CLAIMED
    sheets.append_row_raw(SHEET_ID, f"{_q(TRACKING_TAB)}!A:R", row)


def _blank(row: int) -> None:
    sheets.batch_update(
        SHEET_ID,
        [
            {
                "range": f"{_q(TRACKING_TAB)}!A{row}:R{row}",
                "values": [[""] * TRACKING_WIDTH],
            }
        ],
    )


def release(meta: IntakeMeta) -> None:
    """Blank OUR still-bare claim so Apps Script processes the event; never a result."""
    row = _bare_claim_row(_s(meta.message_id))
    if row is None:
        logger.info("tree_growth: no bare claim to release for %s", meta.message_id)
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
    """Gate the measurement, then fill the claimed tracking row in ONE batch_update."""
    parsed = parse(ctx.text)
    message_id = _s(ctx.intake.message_id) if ctx.intake is not None else ""
    contributor_name = _s(ctx.intake.contributor_name) if ctx.intake is not None else ""
    operator = is_operator(ctx)
    tree = find_tree(parsed.tree_id, read_sunmint_trees())
    plan = plan_for(parsed, tree, operator)
    if ctx.dry_run:
        return plan
    if ctx.intake is None:
        raise RuntimeError("tree_growth: no intake meta -- nothing claimed to complete")
    audit_row = _claimed_row(message_id)
    if audit_row is None:
        raise RuntimeError(f"tree_growth: claimed row for {message_id} is gone")

    if plan.outcome == SKIPPED:
        # The GAS writes no tracking row for a skip either (:309); do not leave a marker.
        logger.info("tree_growth: skipping %s -- %s", message_id, plan.skip)
        _blank(audit_row)
        return plan

    plan.tracking = tracking_row(
        parsed,
        _s(ctx.intake.update_id),
        message_id,
        contributor_name,
        _now(),
    )
    sheets.batch_update(
        SHEET_ID,
        [
            {
                "range": (
                    f"{_q(TRACKING_TAB)}!A{audit_row}:{_col_letter(TRACKING_WIDTH - 1)}{audit_row}"
                ),
                "values": [plan.tracking],
            }
        ],
    )
    logger.info(
        "tree_growth: PROCESSED tree=%s species=%s dbh=%s msg_id=%s operator=%s",
        parsed.tree_id,
        parsed.species,
        parsed.dbh,
        message_id,
        operator,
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
        spreadsheet_id=SHEET_ID,
        handler=handle,
        dedupe_key=dedupe_key,
        claim=claim,
        release=release,
        open_claims=open_claims,
        replaces_actions=(GAS_ACTION,),
    )
)
