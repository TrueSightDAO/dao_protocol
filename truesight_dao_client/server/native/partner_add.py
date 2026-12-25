"""[KAN-317] ``[PARTNER ADD EVENT]`` native in Edgar.

Port of ``processPartnerAddsFromTelegramChatLogs``
(``process_partner_add_telegram_logs.js``, project ``1NpHrKJW8Q4suu6...``): one
governor-signed submission from dapp ``partner_add.html`` becomes one row on the
main ledger's ``DAO Partners`` tab (A-J, the layout ``ensureDAOPartnersSheet_``
creates). The route already refuses a non-governor signer for this tag
(``routes/dao.py`` ``_GOVERNOR_ONLY_EVENTS``).

Row (``appendPartnerAddRow_``)::

    A partner_id        slugify_(Partner Name)
    B partner_name      Partner Name
    C partner_page_url  https://agroverse.shop/partners/<slug>/
    D status            active
    E contributor_contact_id  "<Governor Name> - <Partner Name>"
    F location          last two comma parts of Address ("Berkeley, CA 94704")
    G notes             "<Type> partner. Onboarded <UTC date>. <About>"
    H last_synced_at    UTC ISO time with milliseconds
    I partner type      Type
    J address           Address

Deliberate differences from the Apps Script
===========================================
* **Dedupe.** The Apps Script builds its seen set from col A (slug) | col B (name)
  but looks up Partner Name | Email, so nothing ever matches: every run re-appends
  every partner add still in its 200-row scan window (Kopi Bar & Bakery is on the
  tab twice). Here an event whose slug is already in col A is a duplicate and
  writes nothing. The tab has no email column, so the slug is the only key.
* **No claim row.** DAO Partners feeds the public partner pages, so a bare marker
  row must never appear on it. One append is the whole write, and the slug check
  above makes a replay a no-op. The flow therefore declares no claim.
* Text cells are written with the formula guard.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone

from ..sheets import base as sheets
from .base import FlowSpec, NativeContext, NotApplicable, register

logger = logging.getLogger("dao_protocol.native.partner_add")

FLOW = "partner_add"
EVENT_TAG = "[PARTNER ADD EVENT]"
GAS_ACTION = "processPartnerAddsFromTelegramChatLogs"

MAIN_LEDGER_ID = "1GE7PUq-UT6x2rBN-Q2ksogbWpgyuh2SaxJyG_uEK6PU"
TAB = "DAO Partners"
HEADERS = [
    "partner_id",
    "partner_name",
    "partner_page_url",
    "status",
    "contributor_contact_id",
    "location",
    "notes",
    "last_synced_at",
    "partner type",
    "address",
]
PARTNER_URL = "https://agroverse.shop/partners/{slug}/"

_FIELD_RE = re.compile(r"^([A-Za-z][A-Za-z0-9_\s/\-]*):\s*(.*)$")


def _q(tab: str) -> str:
    return sheets.quoted_prefix(tab)


def _text(value: str) -> str:
    """A string Sheets would read as a formula is written as text."""
    if value[:1] in ("=", "+", "-", "@"):
        return "'" + value
    return value


def parse(text: str) -> dict:
    """``parsePartnerAddText_``: ``- Label: value`` lines above the signature."""
    result: dict = {}
    body = str(text or "").split("--------", 1)[0]
    for raw in re.split(r"\r?\n", body):
        line = raw.strip()
        if not line or line.startswith(EVENT_TAG):
            continue
        if line[0] == "-":
            line = line[1:].strip()
        m = _FIELD_RE.match(line)
        if not m:
            continue
        key = re.sub(r"[\s\-]+", "_", m.group(1).strip().lower())
        result[key] = m.group(2).strip()
    return result


def slugify(name: str) -> str:
    """``slugify_``."""
    slug = re.sub(r"[^a-z0-9]+", "-", str(name or "").lower())
    return re.sub(r"^-|-$", "", slug)


def location(address: str) -> str:
    """The last two comma parts of the address (the Apps Script's city, state)."""
    parts = address.split(",")
    if len(parts) >= 2:
        return (parts[-2] + "," + parts[-1]).strip()
    return address


def partner_row(fields: dict, now: datetime) -> list:
    """``appendPartnerAddRow_`` row A-J."""
    name = fields.get("partner_name", "")
    slug = slugify(name)
    kind = fields.get("type", "")
    notes = f"{kind} partner. Onboarded {now.strftime('%Y-%m-%d')}."
    if fields.get("about"):
        notes += " " + fields["about"]
    address = fields.get("address", "")
    stamp = now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"
    return [
        slug,
        _text(name),
        PARTNER_URL.format(slug=slug),
        "active",
        _text(f"{fields.get('governor_name', '')} - {name}"),
        _text(location(address)),
        _text(notes),
        stamp,
        _text(kind),
        _text(address),
    ]


def _ensure_tab() -> None:
    """``ensureDAOPartnersSheet_``: create the tab with its headers when missing."""
    try:
        sheets.sheet_id(MAIN_LEDGER_ID, TAB)
        return
    except KeyError:
        pass
    logger.info("partner_add: creating the %s tab", TAB)
    sheets.sheets_service(None).spreadsheets().batchUpdate(
        spreadsheetId=MAIN_LEDGER_ID,
        body={"requests": [{"addSheet": {"properties": {"title": TAB}}}]},
    ).execute()
    sheets.batch_update(MAIN_LEDGER_ID, [{"range": f"{_q(TAB)}!A1:J1", "values": [HEADERS]}])


def _slugs() -> set:
    rows = sheets.get_values(MAIN_LEDGER_ID, f"{_q(TAB)}!A2:A") or []
    return {str(r[0]).strip().lower() for r in rows if r and str(r[0]).strip()}


@dataclass
class Plan:
    outcome: str = ""
    slug: str = ""
    row: list = field(default_factory=list)


def build_plan(text: str, now: datetime) -> Plan:
    fields = parse(text)
    if not fields.get("partner_name", "").strip() or not fields.get("email", "").strip():
        return Plan(outcome="SKIPPED_MISSING_FIELDS")
    row = partner_row(fields, now)
    slug = row[0]
    if slug and slug in _slugs():
        return Plan(outcome="DUPLICATE", slug=slug)
    return Plan(outcome="ADD", slug=slug, row=row)


def handle(ctx: NativeContext) -> Plan:
    """Append the partner row; dry_run computes it and writes nothing."""
    if EVENT_TAG not in (ctx.text or ""):
        raise NotApplicable("no [PARTNER ADD EVENT] tag")
    _ensure_tab()
    plan = build_plan(ctx.text, datetime.now(timezone.utc))
    if plan.outcome == "ADD" and not ctx.dry_run:
        sheets.append_row_raw(MAIN_LEDGER_ID, f"{_q(TAB)}!A:J", plan.row)
    return plan


def dedupe_key(text: str) -> str:
    """The slug: public, and the key the duplicate check uses."""
    return slugify(parse(text).get("partner_name", ""))


SPEC = register(
    FlowSpec(
        name=FLOW,
        event_tags=(EVENT_TAG,),
        spreadsheet_id=MAIN_LEDGER_ID,
        handler=handle,
        dedupe_key=dedupe_key,
        replaces_actions=(GAS_ACTION,),
    )
)
