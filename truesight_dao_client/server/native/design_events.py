#!/usr/bin/env python3
"""[KAN-319] [DESIGN UPLOAD EVENT] + [DESIGN ORDER EVENT] native in Edgar.

There was never an Apps Script processor to port: no project among the 53 scanned
contains ``processDesignEvents`` / ``processDesignOrderEvents``, Edgar logs
"no webhook URL for processDesignEvents" on every one of the 18 events (12 uploads +
8 orders, 2026-07-16 .. 2026-12-24), and the dedup tab the route logs to
("Design Events" in the Telegram Chat Logs workbook) did not exist, so
``sheets.design_events_log`` failed silently and the events died.

Both events come from agroverse_shop ``js/white-label.js``. The submit route has
ALREADY done, before dispatch:

* verified the signature,
* uploaded the design PNG into TrueSightDAO/agroverse-designs,
* written ``designs/<sha256(email)>/<design_id>.json`` for an upload,
* called ``design_events_log.log_upload`` / ``log_order`` (which now lands, because
  this flow ensures the tab exists).

So this flow is the completion half:

1. ensure the ``Design Events`` tab exists with the documented A-J headers (governor
   OK 2026-12-25: the one allowed new tab);
2. claim the Design Events row before the intake row is appended (col G
   Pending -> Processing) -- the route's own log_upload/log_order then sees the row
   and appends nothing;
3. UPLOAD: make sure the design JSON exists (write it if missing), G = 'Recorded';
4. ORDER: append the order to the design JSON (idempotent on timestamp+sku+quantity),
   G = 'Ordered', then ONE Telegram notice to the DAO group --
   'White-label order: <qty> x <sku>, design <id8>' (no email, no other PII).

Deliberate decisions / TODOs
============================
* An order event carries NO ``Order ID``, so the effective order id is
  ``Order ID`` -> ``Timestamp`` -> intake ``update_id`` (see
  ``design_events_log.order_dedupe_id``, fixed in this same PR). TODO: when BOTH
  Order ID and Timestamp are missing the claim row keys on the update id and the
  route-side ``log_order`` (which cannot see the update id) may append a second,
  Pending row.
* Like the producer there is NO authority check: any verified signer may upload a
  design or place an order.
* An order whose design JSON is absent gets a stub JSON before the order is
  appended, so the order is not lost. TODO: confirm that this beats dropping it.
* Replaying the 20 historical events through this code is a separate idempotent
  one-off (Envoy runs it after merge).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass, replace
from datetime import datetime, timezone

import requests

from ..services import github_upload
from ..sheets import base as sheets
from ..sheets import design_events_log as log
from .base import FlowSpec, IntakeMeta, NativeContext, NotApplicable, register

logger = logging.getLogger("dao_protocol.native.design_events")

FLOW = "design_events"
TAG_UPLOAD = "[DESIGN UPLOAD EVENT]"
TAG_ORDER = "[DESIGN ORDER EVENT]"
EVENT_UPLOAD = "DESIGN UPLOAD EVENT"
EVENT_ORDER = "DESIGN ORDER EVENT"
GAS_ACTIONS = ("processDesignEvents", "processDesignOrderEvents")

OPS_SHEET_ID = log.SPREADSHEET_ID
TAB = log.SHEET
WIDTH = 10
HEADERS = [
    "update_id",
    "event_type",
    "email",
    "design_id",
    "order_id",
    "filename",
    "status",
    "created_at",
    "signature_verification",
    "raw_text",
]

DESIGNS_OWNER, DESIGNS_REPO, DESIGNS_BRANCH = "TrueSightDAO", "agroverse-designs", "main"

STATUS_PENDING = "Pending"
STATUS_PROCESSING = "Processing"
STATUS_RECORDED = "Recorded"
STATUS_ORDERED = "Ordered"
STATUS_ERROR = "Error"
TERMINAL = (STATUS_RECORDED, STATUS_ORDERED)

TOKEN_ENV = "DAO_PROTOCOL_TELEGRAM_API_TOKEN"
CHAT_ENV = "DAO_PROTOCOL_DESIGN_TELEGRAM_CHAT_ID"
DAO_GROUP_CHAT_ID = "-1002190388985"

SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")

_tab_ready = False


# --------------------------------------------------------------------------- helpers


def _q(tab: str) -> str:
    return sheets.quoted_prefix(tab)


def _s(value: object) -> str:
    return str(value if value is not None else "").strip()


def _text(value: object) -> object:
    """A string Sheets would read as a formula is written as text."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@"):
        return "'" + value
    return value


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _local_id() -> str:
    """Row id for a row created without an intake row (backfill)."""
    return "DE_" + datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")


def _extract(text: str, label: str) -> str:
    """``_extract_field`` of routes/dao.py: one ``- <label>:`` header line."""
    norm = re.sub(r"\r\n?", "\n", text or "")
    header = norm.split("\n--------", 1)[0]
    m = re.search(rf"(?im)^-\s*{re.escape(label)}:\s*(.+)$", header)
    return m.group(1).strip() if m else ""


# --------------------------------------------------------------------------- parsing


@dataclass(frozen=True)
class Parsed:
    event: str = ""
    email: str = ""
    design_id: str = ""
    filename: str = ""
    dimensions: str = ""
    quantity: str = ""
    sku: str = ""
    unit_price: str = ""
    timestamp: str = ""
    order_id: str = ""
    error: str = ""

    @property
    def event_name(self) -> str:
        return self.event.strip("[]")

    @property
    def email_norm(self) -> str:
        return self.email.lower().strip()

    @property
    def email_hash(self) -> str:
        return hashlib.sha256(self.email_norm.encode("utf-8")).hexdigest()

    @property
    def json_path(self) -> str:
        return f"designs/{self.email_hash}/{self.design_id}.json"

    @property
    def dedupe_id(self) -> str:
        """Col E: the order id, else the event timestamp (same key as log_order)."""
        return self.order_id or self.timestamp


def parse(text: str) -> Parsed:
    """Extract the design fields from one submission. Never raises."""
    raw = str(text or "")
    if TAG_UPLOAD in raw:
        event = TAG_UPLOAD
    elif TAG_ORDER in raw:
        event = TAG_ORDER
    else:
        return Parsed(error="Missing event tag.")
    email = _extract(raw, "Email").lower().strip()
    design_id = _extract(raw, "Design ID")
    timestamp = _extract(raw, "Timestamp")
    if not email:
        return Parsed(event=event, error="Missing - Email: line.")
    if "@" not in email:
        return Parsed(event=event, email=email, error='Email does not contain "@".')
    if not design_id:
        return Parsed(event=event, email=email, error="Missing - Design ID: line.")
    if not SAFE_ID_RE.match(design_id):
        return Parsed(event=event, email=email, error="Design ID is not a safe path segment.")
    common = {"event": event, "email": email, "design_id": design_id, "timestamp": timestamp}
    if event == TAG_UPLOAD:
        return Parsed(
            filename=_extract(raw, "Filename"),
            dimensions=_extract(raw, "Dimensions"),
            **common,
        )
    return Parsed(
        quantity=_extract(raw, "Quantity"),
        sku=_extract(raw, "SKU"),
        unit_price=_extract(raw, "Unit Price"),
        order_id=_extract(raw, "Order ID"),
        **common,
    )


# --------------------------------------------------------------------------- sheet access


def _ensure_tab() -> None:
    """Create the Design Events tab (+ A-J headers) when it is missing."""
    global _tab_ready
    if _tab_ready:
        return
    svc = sheets.sheets_service(None)
    meta = (
        svc.spreadsheets()
        .get(spreadsheetId=OPS_SHEET_ID, fields="sheets.properties.title")
        .execute()
    )
    titles = {s.get("properties", {}).get("title", "") for s in meta.get("sheets", [])}
    if TAB not in titles:
        logger.info("design_events: creating the %s tab (governor OK 2026-12-25)", TAB)
        svc.spreadsheets().batchUpdate(
            spreadsheetId=OPS_SHEET_ID,
            body={"requests": [{"addSheet": {"properties": {"title": TAB}}}]},
        ).execute()
        sheets.batch_update(OPS_SHEET_ID, [{"range": f"{_q(TAB)}!A1:J1", "values": [HEADERS]}])
    _tab_ready = True


def _rows() -> list:
    _ensure_tab()
    return sheets.get_values(OPS_SHEET_ID, f"{_q(TAB)}!A2:J") or []


def _matches(row: list, parsed: Parsed) -> bool:
    """Does this Design Events row belong to ``parsed``'s event?"""
    if _s(sheets.cell(row, log.COL_EVENT_TYPE)) != parsed.event_name:
        return False
    if _s(sheets.cell(row, log.COL_EMAIL)).lower() != parsed.email_norm:
        return False
    if parsed.event_name == EVENT_UPLOAD:
        return _s(sheets.cell(row, log.COL_DESIGN_ID)) == parsed.design_id
    return _s(sheets.cell(row, log.COL_ORDER_ID)) == parsed.dedupe_id


def _find(parsed: Parsed) -> tuple[int | None, list]:
    """(sheet row, row values) of this event in Design Events, or (None, [])."""
    for i, row in enumerate(_rows()):
        if row and _matches(row, parsed):
            return i + 2, row
    return None, []


def _set_status(row: int, status: str) -> None:
    sheets.update_cell(OPS_SHEET_ID, f"{_q(TAB)}!G{row}", status)


def _row_values(update_id: str, parsed: Parsed, status: str, raw_text: str) -> list:
    """One Design Events row, A-J (the layout design_events_log documents)."""
    filename = parsed.filename
    if not filename and parsed.event_name == EVENT_ORDER:
        filename = f"qty={parsed.quantity}"
    return [
        update_id,
        parsed.event_name,
        _text(parsed.email_norm),
        _text(parsed.design_id),
        _text(parsed.dedupe_id),
        _text(filename),
        status,
        _now(),
        "success",
        (raw_text or "")[:500],
    ]


# --------------------------------------------------------------------------- claim / release


def _job_key(parsed: Parsed, update_id: str) -> Parsed:
    """Key an order event with no Order ID and no Timestamp on the update id."""
    if parsed.event_name == EVENT_ORDER and not parsed.dedupe_id:
        return replace(parsed, order_id=update_id)
    return parsed


def claim(meta: IntakeMeta) -> None:
    """Mark the Design Events row Processing before the intake row is appended."""
    parsed = parse(meta.text)
    if parsed.error:
        raise NotApplicable(parsed.error)
    parsed = _job_key(parsed, _s(meta.update_id))
    row, values = _find(parsed)
    if row is not None:
        current = _s(sheets.cell(values, log.COL_STATUS))
        if current in TERMINAL:
            raise NotApplicable(f"design event already {current}")
        _set_status(row, STATUS_PROCESSING)
        return
    if not _s(meta.update_id):
        raise NotApplicable("no update id to claim")
    sheets.append_row_raw(
        OPS_SHEET_ID,
        f"{_q(TAB)}!A:J",
        _row_values(_s(meta.update_id), parsed, STATUS_PROCESSING, meta.text),
    )


def release(meta: IntakeMeta) -> None:
    """Return OUR still-open claim to Pending; never a completed one."""
    parsed = parse(meta.text)
    if parsed.error:
        return
    parsed = _job_key(parsed, _s(meta.update_id))
    row, values = _find(parsed)
    if row is None or _s(sheets.cell(values, log.COL_STATUS)) != STATUS_PROCESSING:
        return
    _set_status(row, STATUS_PENDING)


def open_claims() -> list[str]:
    """KAN-312: update ids of claims still sitting in Processing."""
    return [
        _s(sheets.cell(row, log.COL_UPDATE_ID))
        for row in _rows()
        if row
        and _s(sheets.cell(row, log.COL_STATUS)) == STATUS_PROCESSING
        and _s(sheets.cell(row, log.COL_UPDATE_ID))
    ]


def seen(text: str) -> bool:
    """True when this event already reached a terminal status (Recorded/Ordered)."""
    parsed = parse(text)
    if parsed.error:
        return False
    _, values = _find(parsed)
    if not values:
        return False
    return _s(sheets.cell(values, log.COL_STATUS)) in TERMINAL


# --------------------------------------------------------------------------- design JSON


def _design_body(parsed: Parsed) -> dict:
    return {
        "design_id": parsed.design_id,
        "email_hash": parsed.email_hash,
        "filename": parsed.filename,
        # KAN-327: the repo is private; Edgar serves the PNG via a signed URL.
        "image_path": f"{parsed.json_path[: -len('.json')]}.png",
        "dimensions": parsed.dimensions or "4x2in",
        "created_at": parsed.timestamp,
        "orders": [],
    }


def _ensure_design_json(parsed: Parsed) -> bool:
    """True when ``designs/<hash>/<id>.json`` exists (written here if missing)."""
    if github_upload.get_file_content(DESIGNS_OWNER, DESIGNS_REPO, parsed.json_path):
        return True
    return bool(
        github_upload.write_design_json(
            DESIGNS_OWNER,
            DESIGNS_REPO,
            DESIGNS_BRANCH,
            parsed.json_path,
            _design_body(parsed),
        )
    )


def _order_entry(parsed: Parsed) -> dict:
    """The order as it goes into the design JSON. No email, no PII."""
    return {
        "quantity": parsed.quantity,
        "sku": parsed.sku,
        "unit_price": parsed.unit_price,
        "ordered_at": parsed.timestamp,
    }


def _order_present(parsed: Parsed) -> bool:
    """Destination guard: this exact order is already in the design JSON."""
    raw = github_upload.get_file_content(DESIGNS_OWNER, DESIGNS_REPO, parsed.json_path)
    if not raw:
        return False
    try:
        body = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return False
    for entry in body.get("orders") or []:
        if (
            _s(entry.get("ordered_at")) == parsed.timestamp
            and _s(entry.get("sku")) == parsed.sku
            and _s(entry.get("quantity")) == parsed.quantity
        ):
            return True
    return False


# --------------------------------------------------------------------------- notify


def _chat_id() -> str:
    return os.environ.get(CHAT_ENV, "").strip() or DAO_GROUP_CHAT_ID


def _telegram(text: str) -> bool:
    """Post one notice to the DAO group. No token configured -> skipped."""
    token = os.environ.get(TOKEN_ENV, "").strip()
    if not token:
        logger.info("design_events: %s unset; notice skipped", TOKEN_ENV)
        return False
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": _chat_id(), "text": text},
            timeout=20,
        )
        return resp.status_code == 200
    except Exception as exc:
        logger.warning("design_events: telegram notice failed: %s", exc)
        return False


def _notify(parsed: Parsed) -> bool:
    return _telegram(
        f"White-label order: {parsed.quantity or '1'} x {parsed.sku or 'unknown-sku'}, "
        f"design {parsed.design_id[:8]}"
    )


# --------------------------------------------------------------------------- handle


@dataclass
class Plan:
    event: str = ""
    design_id: str = ""
    json_path: str = ""
    outcome: str = ""
    status: str = ""
    notes: str = ""
    appended_order: bool = False
    notified: bool = False


def handle(ctx: NativeContext) -> Plan:
    """Complete one design upload or order; dry_run computes and writes nothing."""
    parsed = parse(ctx.text)
    if parsed.error:
        raise NotApplicable(parsed.error)
    if ctx.submitter is None:
        raise NotApplicable("signature not verified")
    # KAN-328: the folder is the VERIFIED signer's, never the typed Email line.
    # Before this, a signer typing another customer's email had a design JSON (and
    # orders) filed under that customer's folder.
    signer_email = (ctx.submitter.email or "").lower().strip()
    if not signer_email:
        raise NotApplicable("verified signer has no email")
    if signer_email != parsed.email_norm:
        logger.warning(
            "design_events: typed Email differs from the verified signer; using the signer"
        )
    parsed = replace(parsed, email=signer_email)
    update_id = _s(ctx.intake.update_id) if ctx.intake else ""
    parsed = _job_key(parsed, update_id)
    if parsed.event_name == EVENT_ORDER and not parsed.dedupe_id:
        raise NotApplicable("no Order ID, no Timestamp and no intake update id")

    row, values = _find(parsed)
    if values and _s(sheets.cell(values, log.COL_SIG_VERIFY)) not in ("", "success"):
        raise NotApplicable("signature not verified on the logged row")

    plan = Plan(event=parsed.event_name, design_id=parsed.design_id, json_path=parsed.json_path)
    if ctx.dry_run:
        plan.outcome = "SHADOW"
        plan.status = _s(sheets.cell(values, log.COL_STATUS)) if values else STATUS_PENDING
        plan.notes = "dry run: nothing written"
        return plan

    if row is None:
        sheets.append_row_raw(
            OPS_SHEET_ID,
            f"{_q(TAB)}!A:J",
            _row_values(update_id or _local_id(), parsed, STATUS_PROCESSING, ctx.text),
        )
        row, values = _find(parsed)
        if row is None:
            raise RuntimeError("design_events: row not found after append")

    current = _s(sheets.cell(values, log.COL_STATUS))
    if current in TERMINAL:
        plan.outcome, plan.status = "ALREADY", current
        return plan
    if current != STATUS_PROCESSING:
        _set_status(row, STATUS_PROCESSING)

    if not _ensure_design_json(parsed):
        _set_status(row, STATUS_ERROR)
        plan.outcome, plan.status = "ERROR", STATUS_ERROR
        plan.notes = "design json missing and could not be written"
        return plan

    if parsed.event_name == EVENT_UPLOAD:
        _set_status(row, STATUS_RECORDED)
        plan.outcome, plan.status = "RECORDED", STATUS_RECORDED
        plan.notes = "design json present"
        return plan

    if _order_present(parsed):
        plan.notes = "order already in the design json"
    elif github_upload.append_order_to_design(
        DESIGNS_OWNER, DESIGNS_REPO, DESIGNS_BRANCH, parsed.json_path, _order_entry(parsed)
    ):
        plan.appended_order = True
    else:
        _set_status(row, STATUS_ERROR)
        plan.outcome, plan.status = "ERROR", STATUS_ERROR
        plan.notes = "append_order_to_design failed"
        return plan

    _set_status(row, STATUS_ORDERED)
    plan.outcome, plan.status = "ORDERED", STATUS_ORDERED
    plan.notified = _notify(parsed)
    return plan


def dedupe_key(text: str) -> str:
    """A stable NON-PII id for the shadow log: event + design id + dedupe id."""
    parsed = parse(text)
    if parsed.error:
        return ""
    return f"{parsed.event_name}:{parsed.design_id}:{parsed.dedupe_id}"


SPEC = register(
    FlowSpec(
        name=FLOW,
        event_tags=(TAG_UPLOAD, TAG_ORDER),
        spreadsheet_id=OPS_SHEET_ID,
        handler=handle,
        seen=seen,
        dedupe_key=dedupe_key,
        claim=claim,
        release=release,
        open_claims=open_claims,
        replaces_actions=GAS_ACTIONS,
    )
)
