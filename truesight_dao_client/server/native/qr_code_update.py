#!/usr/bin/env python3
"""[QR CODE UPDATE EVENT] handled natively in Edgar (KAN-282).

Python port of ``processQrCodeUpdatesFromTelegramChatLogs`` in tokenomics
``google_app_scripts/1UrBgqLnn.../process_qr_code_updates.js``. Per submission it:

* parses the event (QR code, status, owner email, member, guardian name/email,
  buyer name, Stripe block, guardian override signer) -- :func:`parse`;
* finds the QR row on ``Agroverse QR codes`` (Main Ledger) and writes the same
  cells the Apps Script writes, with the same KAN-239 guardian guard
  (:func:`decide_guardian_write`) and the same Stripe checkout link rules;
* records the run on the ``QR Code Update`` tracking tab -- the tab the Apps
  Script cron dedupes on (col A = Telegram Chat Logs row, col B = update id).

Cron coexistence (governor decision 2026-12-21: crons stay on for 7 days): the
tracking row is CLAIMED before the intake row exists (:func:`claim`, col B =
update id, so the cron skips it), COMPLETED by the handler (col A = row number,
change columns, ``Processed By`` = :data:`PROCESSED_BY`), and RELEASED on failure
(:func:`release` blanks A/B so the cron processes the event instead).
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from ..certificates import tree_certificate
from ..sheets import base as sheets
from .base import FlowSpec, IntakeMeta, NativeContext, Submitter, managed_ledger_key, register

logger = logging.getLogger("dao_protocol.native.qr_code_update")

FLOW = "qr_code_update"
EVENT_TAG = "[QR CODE UPDATE EVENT]"
GAS_ACTION = "processQrCodeUpdatesFromTelegramChatLogs"

OPS_SHEET_ID = "1qbZZhf-_7xzmDTriaJVWj6OZshyQsFkdsAV8-pyzASQ"
CHAT_LOGS_TAB = "Telegram Chat Logs"
TRACKING_TAB = "QR Code Update"
MAIN_LEDGER_ID = "1GE7PUq-UT6x2rBN-Q2ksogbWpgyuh2SaxJyG_uEK6PU"
QR_TAB = "Agroverse QR codes"
STRIPE_TAB = "Stripe Social Media Checkout ID"
SHEET_TZ = ZoneInfo("America/Los_Angeles")  # the Main Ledger's spreadsheet timezone

PROCESSED_BY = "Edgar native (KAN-282)"
CLAIMED_BY = "Edgar native (KAN-282) - claimed"
RELEASED_BY = "Edgar native (KAN-282) - released to Apps Script"

# Agroverse QR codes, 0-based (identical to the Apps Script constants).
QR_COL = 0  # A
STATUS_COL = 3  # D
MANAGER_COL = 20  # U
STRIPE_SESSION_COL = 25  # Z
SOLD_DATE_COL = 26  # AA
BUYER_NAME_COL = 34  # AI

# Stripe Social Media Checkout ID, 1-based (identical to the Apps Script constants).
STRIPE_COL_SESSION = 3  # C
STRIPE_COL_SHIPPING = 13  # M
STRIPE_COL_TRACKING = 14  # N
STRIPE_COL_QR = 16  # P (positional, as in Apps Script)

GUARDIAN_OVERRIDE_SIGNERS = ("admin@truesight.me", "sophia@truesight.me")
GUARDIAN_OVERRIDE_LABEL = "Guardian Override Signer"


def normalize_email(raw: object) -> str:
    """Lower-case/trim an email for comparison; blank for anything absent."""
    return "" if raw is None else str(raw).strip().lower()


def is_authorized_override_signer(submitter: object) -> bool:
    """KAN-311: only a SIGNATURE-VERIFIED admin, service signer or governor may override.

    ``submitter`` is the :class:`~.base.Submitter` the submit route resolved from the
    signature it verified against an ACTIVE key. The ``- Guardian Override Signer:``
    line in the message text is attacker controlled: :func:`parse` keeps it for audit
    only and it is NEVER consulted here.
    """
    if not isinstance(submitter, Submitter):
        return False
    if submitter.is_governor:
        return True
    return normalize_email(submitter.email) in GUARDIAN_OVERRIDE_SIGNERS


VALID_STATUSES = (
    "SCHEDULED_FOR_MINTING",
    "MINTED",
    "WAREHOUSED",
    "ON CONSIGNMENT",
    "CACAO CIRCLE",
    "LOST",
    "SOLD",
    "RESERVED",
    "TREE_PLANTING_FUNDS_TRANSFERRED",
    "EXPENSED",
    "ASSIGNED_TO_TREE",
    "GIFT",
)

_NO_CHANGE = re.compile(r"^--\s*no change\s*--$", re.I)
_EMAIL = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


# --- parsing (port of extractQrCodeUpdateInfo) --------------------------------


@dataclass
class QrUpdate:
    qr_code: str | None = None
    member: str | None = None
    status: str | None = None
    email: str | None = None
    guardian_name: str | None = None
    buyer_name: str | None = None
    guardian_email: str | None = None
    override_signer: str | None = None  # AUDIT ONLY (parsed from text, never trusted)
    verified_signer: Submitter | None = None  # KAN-311: the signature-verified signer
    has_stripe_update: bool = False
    stripe_session_id: str = ""
    shipping_provider: str = ""
    tracking_number: str = ""


def normalize(raw: str | None) -> str:
    """Port of normalizeQrUpdateMessageForParsing_."""
    m = (raw or "").lstrip("﻿")
    m = m.replace("\r\n", "\n").replace("\r", "\n")
    m = re.sub("[–—−‐‑]", "-", m)
    m = m.replace(" ", " ")
    if "\n" not in m and "\\n" in m:
        m = m.replace("\\n", "\n")
    return m


def _field(message: str, pattern: str) -> str | None:
    match = re.search(pattern, message, re.I)
    return match.group(1).strip() if match else None


def _optional(value: str | None) -> str | None:
    """Blank or the '-- No change --' placeholder means 'not supplied'."""
    if not value or _NO_CHANGE.match(value):
        return None
    return value


def _stripe_value(raw: str | None) -> str:
    """Port of normalizeStripeUpdateField_: '(none)' means empty."""
    v = (raw or "").strip()
    return "" if re.fullmatch(r"\(none\)", v, re.I) else v


def canonical_session_id(raw: str | None) -> str:
    """Port of canonicalStripeSessionId_."""
    s = re.sub(r"^['\"]+|['\"]+$", "", (raw or "").strip())
    if not s:
        return ""
    match = re.search(r"\b(cs_(?:live|test)_[A-Za-z0-9_]+)", s)
    return match.group(1) if match else s


def parse(message: str | None) -> QrUpdate:
    """Port of extractQrCodeUpdateInfo (same regexes, same precedence)."""
    m = normalize(message)
    out = QrUpdate()
    out.qr_code = _field(m, r"-\s+QR Code:\s*([^\n]+)")
    out.member = _field(m, r"-\s+Associated Member:\s*([^\n]+)")
    out.guardian_name = _optional(_field(m, r"-\s+Tree Guardian Name:\s*([^\n]+)"))
    out.buyer_name = _optional(_field(m, r"-\s+Buyer(?:\s+Name)?\s*:\s*([^\n]+)"))
    guardian_email = _optional(_field(m, r"-\s+Tree Guardian Email:\s*([^\n]+)"))
    if guardian_email and _EMAIL.match(guardian_email):
        out.guardian_email = guardian_email
    elif guardian_email:
        logger.info("qr_code_update: ignoring malformed Tree Guardian Email; AJ unchanged")
    out.override_signer = _field(m, r"-\s+" + GUARDIAN_OVERRIDE_LABEL + r":\s*([^\n]+)")
    status = _field(m, r"-\s+New Status:\s*([^\n]+)")
    if status:
        out.status = next((s for s in VALID_STATUSES if s.upper() == status.upper()), None)
        if out.status is None:
            logger.info("qr_code_update: invalid status %r -- skipping status update", status)
    out.email = _field(m, r"-\s+New Email:\s*([^\n@]+@[^\n@]+\.[^\n@]+)")
    if re.search(r"(?:^|\n)\s*-?\s*Stripe Session ID\s*:", m, re.I):
        out.has_stripe_update = True
        session = re.search(
            r"(?:^|\n)\s*-\s*Stripe Session ID\s*:\s*([^\n]*)", m, re.I
        ) or re.search(r"(?:^|\n)\s*Stripe Session ID\s*:\s*([^\n]*)", m, re.I)
        ship = re.search(r"(?:^|\n)\s*-\s*Shipping Provider\s*:\s*([^\n]*)", m, re.I)
        track = re.search(r"(?:^|\n)\s*-\s*Tracking Number\s*:\s*([^\n]*)", m, re.I)
        out.stripe_session_id = _stripe_value(session.group(1) if session else "")
        out.shipping_provider = _stripe_value(ship.group(1) if ship else "")
        out.tracking_number = _stripe_value(track.group(1) if track else "")
    return out


# --- the KAN-239 guardian guard (port of decideGuardianWrite_) ----------------


@dataclass(frozen=True)
class GuardDecision:
    allowed: bool
    reason: str = ""
    overridden: bool = False


def decide_guardian_write(
    owner: object, existing: object, nxt: object, override_signer: object, require_owner: bool
) -> GuardDecision:
    """KAN-239 owner guard, hardened by KAN-311.

    ``override_signer`` MUST be the SIGNATURE-VERIFIED submitter email -- never the
    ``- Guardian Override Signer:`` value parsed out of the message text. An
    owner-gated cell can only be overwritten by a verified admin or governor.
    """
    owner_s = "" if owner is None else str(owner).strip()
    existing_s = "" if existing is None else str(existing).strip()
    next_s = "" if nxt is None else str(nxt).strip()
    if require_owner and not owner_s:
        return GuardDecision(
            False,
            "no Owner Email recorded; guardian cannot be set until the tree is linked to an owner",
        )
    if existing_s and existing_s != next_s:
        if not is_authorized_override_signer(override_signer):
            return GuardDecision(
                False, f'already holds "{existing_s}"; a governor/admin override is required'
            )
        return GuardDecision(True, overridden=True)
    return GuardDecision(True)


# --- sheet helpers -------------------------------------------------------------


def col_letter(index0: int) -> str:
    """0-based column index -> A1 letters."""
    n = index0 + 1
    letters = ""
    while n:
        n, rem = divmod(n - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def _q(tab: str) -> str:
    return sheets.quoted_prefix(tab)


def _header_index(headers: list, label: str) -> int:
    """0-based index of the first header equal to ``label`` (case/space-insensitive), or -1."""
    needle = label.strip().lower()
    for i, h in enumerate(headers):
        if str(h or "").strip().lower() == needle:
            return i
    return -1


def _cell(row: list, idx: int) -> str:
    return str(row[idx]).strip() if 0 <= idx < len(row) and row[idx] is not None else ""


@dataclass
class Plan:
    """What one submission writes. Returned in every mode (shadow evidence)."""

    qr_code: str | None
    qr_row: int | None = None
    cells: dict[str, object] = field(default_factory=dict)  # A1 -> value on QR_TAB
    stripe_cells: dict[str, object] = field(default_factory=dict)  # A1 -> value on STRIPE_TAB
    refused: list[str] = field(default_factory=list)
    tracking: dict[str, object] = field(default_factory=dict)
    outcome: str = ""
    override_text_ignored: str = ""  # KAN-311: text signer, recorded but never trusted
    certificate: dict[str, object] = field(default_factory=dict)
    guardian_renamed: bool = False  # a verified governor/admin replaced an existing name


def _stripe_writes(update: QrUpdate) -> dict[str, object]:
    """Port of applyStripeCheckoutLinkForQrCode_, as a dict of cell writes."""
    rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(STRIPE_TAB)}!A2:P")
    qr = (update.qr_code or "").strip()
    sess = canonical_session_id(update.stripe_session_id)
    writes: dict[str, object] = {}
    p_col = col_letter(STRIPE_COL_QR - 1)
    if not rows:
        if sess:
            raise RuntimeError("Stripe sheet has no data rows")
        return writes
    for offset in range(len(rows) - 1, -1, -1):
        r = offset + 2
        p_val = _cell(rows[offset], STRIPE_COL_QR - 1)
        if p_val == qr and (
            not sess or canonical_session_id(_cell(rows[offset], STRIPE_COL_SESSION - 1)) != sess
        ):
            writes[f"{p_col}{r}"] = ""
    if not sess:
        return writes
    for offset in range(len(rows) - 1, -1, -1):
        r = offset + 2
        if canonical_session_id(_cell(rows[offset], STRIPE_COL_SESSION - 1)) == sess:
            writes[f"{col_letter(STRIPE_COL_SHIPPING - 1)}{r}"] = update.shipping_provider.strip()
            writes[f"{col_letter(STRIPE_COL_TRACKING - 1)}{r}"] = update.tracking_number.strip()
            writes[f"{p_col}{r}"] = qr
            return writes
    raise RuntimeError(f"Stripe Session ID not found in {STRIPE_TAB}: {sess}")


def build_plan(update: QrUpdate, now: datetime, verified_signer: object = None) -> Plan:
    """Read the QR row and decide every write. Raises when Apps Script would error.

    KAN-311: ``verified_signer`` is the signature-verified :class:`Submitter`, and it is
    the ONLY authority that can override an owner-gated cell. The text-parsed
    ``Guardian Override Signer`` line is recorded for audit and ignored.
    """
    plan = Plan(qr_code=update.qr_code)
    signer = verified_signer if verified_signer is not None else update.verified_signer
    if not update.qr_code:
        plan.outcome = "skipped: no QR code in message"
        return plan
    headers, *rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(QR_TAB)}!A1:AL") or [[]]
    index = next((i for i, row in enumerate(rows) if _cell(row, QR_COL) == update.qr_code), None)
    if index is None:
        raise LookupError(f'QR code "{update.qr_code}" not found in {QR_TAB}')
    plan.qr_row = index + 2
    row = list(rows[index]) + [""] * max(0, len(headers) - len(rows[index]))

    def put(col0: int, value: object) -> None:
        plan.cells[f"{col_letter(col0)}{plan.qr_row}"] = value
        while len(row) <= col0:
            row.append("")
        row[col0] = value

    def guarded(label: str, value: str, require_owner: bool = True) -> None:
        col0 = _header_index(headers, label)
        if col0 < 0:
            plan.refused.append(f"{label}: header not found; refusing to guess a column")
            return
        owner_col = _header_index(headers, "Owner Email")
        decision = decide_guardian_write(
            _cell(row, owner_col), _cell(row, col0), value, signer, require_owner
        )
        if not decision.allowed:
            plan.refused.append(f"{label}: {decision.reason}")
            return
        if label == "Tree Guardian Name" and decision.overridden:
            plan.guardian_renamed = True
        put(col0, value)

    if update.override_signer:
        # Audit only (KAN-311). This line comes from the message text and cannot
        # authorise anything; keep it so text-vs-verified mismatches stay visible.
        plan.override_text_ignored = update.override_signer
        signer_email = signer.email if isinstance(signer, Submitter) else ""
        if normalize_email(update.override_signer) != normalize_email(signer_email):
            logger.warning(
                "qr_code_update: ignoring text Guardian Override Signer; verified signer is %r",
                signer.name if isinstance(signer, Submitter) else None,
            )
    if update.has_stripe_update:
        plan.stripe_cells = _stripe_writes(update)
        put(STRIPE_SESSION_COL, update.stripe_session_id or "")
    if update.status:
        put(STATUS_COL, update.status)
        if update.status == "SOLD":
            put(SOLD_DATE_COL, now.astimezone(SHEET_TZ).strftime("%Y-%m-%d %H:%M:%S"))
    if update.email:
        # KAN-311: New Email (Owner Email, col L) is gated by the same verified-signer
        # rule. require_owner stays False so an un-owned row can still be bootstrapped;
        # overwriting an EXISTING different Owner Email needs a verified admin/governor.
        guarded("Owner Email", update.email, require_owner=False)
    if update.member:
        put(MANAGER_COL, update.member)
    if update.guardian_name:
        guarded("Tree Guardian Name", update.guardian_name)
    if update.buyer_name:
        put(BUYER_NAME_COL, update.buyer_name)
    if update.guardian_email:
        guarded("Tree Guardian Email", update.guardian_email)
    if not (plan.cells or plan.stripe_cells):
        plan.outcome = "no updates made"
        return plan
    plan.outcome = "updated"
    plan.tracking = {
        "C": update.qr_code,
        "D": update.status or "",
        "E": update.email or "",
        "F": update.member or "",
        "G": now.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.")
        + f"{now.microsecond // 1000:03d}Z",
        "H": PROCESSED_BY,
        "I": update.stripe_session_id or "",
        "J": update.shipping_provider or "",
        "K": update.tracking_number or "",
        "Guardian Name Updated": update.guardian_name or "",
        "Buyer Name Updated": update.buyer_name or "",
        "Tree Guardian Email Updated": update.guardian_email or "",
    }
    return plan


# --- tracking row: claim / complete / release ---------------------------------


def _tracking_row_for(update_id: str) -> int | None:
    """1-based tracking row whose col B is ``update_id`` (newest first), or None."""
    rows = sheets.get_values(OPS_SHEET_ID, f"{_q(TRACKING_TAB)}!B2:B")
    for offset in range(len(rows) - 1, -1, -1):
        if rows[offset] and str(rows[offset][0]).strip() == update_id:
            return offset + 2
    return None


def _chat_log_row_for(message_id: str) -> int | None:
    """1-based Telegram Chat Logs row whose col D is ``message_id``, or None."""
    rows = sheets.get_values(OPS_SHEET_ID, f"{_q(CHAT_LOGS_TAB)}!D1:D")
    for offset in range(len(rows) - 1, -1, -1):
        if rows[offset] and str(rows[offset][0]).strip() == message_id:
            return offset + 1
    return None


def claim(meta: IntakeMeta) -> None:
    """Write the cron's dedupe marker (col B = update id) before the intake row exists."""
    update = parse(meta.text)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    sheets.append_row_raw(
        OPS_SHEET_ID,
        f"{_q(TRACKING_TAB)}!A:K",
        ["", meta.update_id, update.qr_code or "", "", "", "", now, CLAIMED_BY, "", "", ""],
    )


def open_claims() -> list[str]:
    """KAN-312: update ids whose tracking row is still exactly CLAIMED (col H)."""
    rows = sheets.get_values(OPS_SHEET_ID, f"{_q(TRACKING_TAB)}!A2:H") or []
    return [_cell(row, 1) for row in rows if _cell(row, 7) == CLAIMED_BY and _cell(row, 1)]


def release(meta: IntakeMeta) -> None:
    """Blank the claim's A/B so the Apps Script cron processes this submission."""
    row = _tracking_row_for(meta.update_id)
    if row is None:
        logger.warning("qr_code_update: no claim row to release for %s", meta.update_id)
        return
    sheets.batch_update(
        OPS_SHEET_ID,
        [
            {"range": f"{_q(TRACKING_TAB)}!A{row}:B{row}", "values": [["", ""]]},
            {"range": f"{_q(TRACKING_TAB)}!H{row}", "values": [[RELEASED_BY]]},
        ],
    )


def _complete_tracking(meta: IntakeMeta, plan: Plan) -> None:
    row = _tracking_row_for(meta.update_id)
    if row is None:
        raise RuntimeError(f"claim row for {meta.update_id} vanished")
    chat_row = _chat_log_row_for(meta.message_id)
    headers = (sheets.get_values(OPS_SHEET_ID, f"{_q(TRACKING_TAB)}!A1:Z1") or [[]])[0]
    data = [{"range": f"{_q(TRACKING_TAB)}!A{row}", "values": [[chat_row or ""]]}]
    if plan.outcome != "updated":
        data.append(
            {
                "range": f"{_q(TRACKING_TAB)}!H{row}",
                "values": [[f"{PROCESSED_BY} - {plan.outcome}"]],
            }
        )
    for key, value in plan.tracking.items():
        if len(key) == 1:
            data.append({"range": f"{_q(TRACKING_TAB)}!{key}{row}", "values": [[value]]})
            continue
        idx = _header_index(headers, key)
        if idx < 0:
            logger.warning("qr_code_update: tracking header %r not found; not written", key)
            continue
        data.append({"range": f"{_q(TRACKING_TAB)}!{col_letter(idx)}{row}", "values": [[value]]})
    sheets.batch_update(OPS_SHEET_ID, data)


def handle(ctx: NativeContext) -> Plan:
    """Compute the plan; in ``on`` mode write it and complete the claim row."""
    update = parse(ctx.text)
    # KAN-311: thread the SIGNATURE-VERIFIED submitter email into the plan. The
    # '- Guardian Override Signer:' line in ctx.text is never the authority.
    update.verified_signer = ctx.submitter
    plan = build_plan(update, datetime.now(timezone.utc))
    if ctx.dry_run:
        return plan
    if plan.stripe_cells:
        # KAN-335: the Stripe tab is protected; write it with agroverse-ledger-manager.
        sheets.batch_update(
            MAIN_LEDGER_ID,
            [
                {"range": f"{_q(STRIPE_TAB)}!{a1}", "values": [[v]]}
                for a1, v in plan.stripe_cells.items()
            ],
            key_path=managed_ledger_key(),
        )
    if plan.cells:
        sheets.batch_update(
            MAIN_LEDGER_ID,
            [{"range": f"{_q(QR_TAB)}!{a1}", "values": [[v]]} for a1, v in plan.cells.items()],
        )
    if ctx.intake is not None:
        _complete_tracking(ctx.intake, plan)
    _issue_certificate(update, plan)
    for refusal in plan.refused:
        logger.info("qr_code_update: %s REFUSED -- %s", plan.qr_code, refusal)
    return plan


def _issue_certificate(update: QrUpdate, plan: Plan) -> None:
    """A guardian name was just written: if the tree is already linked, this is the moment
    its certificate becomes issuable. tree_certificate re-reads col AD itself and skips a
    QR that is not linked yet (the link event issues it then). Never raises.

    A governor/admin RENAME (KAN-311 override) re-issues an existing certificate with the
    new name (Gary, 2026-12-25); any other write leaves an existing certificate alone."""
    if not update.guardian_name or plan.outcome != "updated":
        return
    if not any(v == update.guardian_name for v in plan.cells.values()):
        return  # the guarded write was refused
    plan.certificate = tree_certificate.issue_for_qr(plan.qr_code, reissue=plan.guardian_renamed)
    logger.info("qr_code_update: %s certificate %s", plan.qr_code, plan.certificate)


def dedupe_key(text: str) -> str:
    return parse(text).qr_code or ""


SPEC = register(
    FlowSpec(
        name=FLOW,
        event_tags=(EVENT_TAG,),
        spreadsheet_id=MAIN_LEDGER_ID,
        handler=handle,
        dedupe_key=dedupe_key,
        claim=claim,
        release=release,
        open_claims=open_claims,
        replaces_actions=(GAS_ACTION,),
    )
)
