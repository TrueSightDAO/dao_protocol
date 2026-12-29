#!/usr/bin/env python3
"""[REPACKAGING SETTLEMENT EVENT] native in Edgar (KAN-303).

Port of ``agroverse-inventory/gas/repackaging-currency-ingest/Code.gs``
``processPostRepackagingCleanup_`` (?action=processPostRepackagingCleanup). Per event:

  1. parse the '- Label: value' payload (``parsePostRepackagingCleanupPayload_``); Composition
     URL and Holder Name are required;
  2. fetch the composition JSON; it must carry ``inputs`` and ``outputs`` arrays;
  3. Deplete Inputs (default true): one NEGATIVE 'offchain transactions' row per input whose
     ``line_kind`` is 'from_holder_inventory' and quantity > 0;
  4. Add Output Locations (default true): one POSITIVE row per output with units > 0 --
     rows are [now, '[REPACKAGING SETTLEMENT EVENT] <note>', holder, signed qty, currency],
     never on the derived 'offchain asset location' tab;
  5. Set Currencies Metadata (default true): for each output's currency row, fill col C
     (Serializable=TRUE when blank/FALSE) and the EMPTY cells of E/F/G/H/I/J (landing page,
     ledger, farm, state, country, year) and M (SKU via the SKU Mapping substring match);
  6. append the 'Repackaging Settlement' record (ops workbook, 15 cols, col O = the JSON log);
  7. Telegram Chat Logs col R = 'PROCESSED:REPACKAGING_SETTLEMENT' -- here via
     ``FlowSpec.intake_marker`` as the intake row is appended.

GAS ``continue``s past a row it cannot process (missing fields, fetch failure, bad schema),
leaving col R blank. Native raises instead, so the runner releases col R: the same end state,
plus an error report.

Deliberate differences (fail-safe):

* the composition URL must be https on raw.githubusercontent.com (every live event is) -- a
  signed URL is otherwise an open fetch from Edgar's network. Anything else is left to GAS;
* all ledger rows go out in ONE ``values.append``; after they land nothing raises.
"""

from __future__ import annotations

import json
import logging
import re
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from ..config import get_settings
from ..sheets import base as sheets
from .base import FlowSpec, IntakeMeta, NativeContext, NotApplicable, register

logger = logging.getLogger("dao_protocol.native.repackaging_settlement")

FLOW = "repackaging_settlement"
TAG = "[REPACKAGING SETTLEMENT EVENT]"
GAS_ACTION = "processPostRepackagingCleanup"

OPS_SHEET_ID = "1qbZZhf-_7xzmDTriaJVWj6OZshyQsFkdsAV8-pyzASQ"
MAIN_LEDGER_ID = "1GE7PUq-UT6x2rBN-Q2ksogbWpgyuh2SaxJyG_uEK6PU"
CHAT_LOGS_TAB = "Telegram Chat Logs"
OFFCHAIN_TAB = "offchain transactions"
CURRENCIES_TAB = "Currencies"
RECORD_TAB = "Repackaging Settlement"

PROCESSED_MARKER = "PROCESSED:REPACKAGING_SETTLEMENT"
SCAN_BATCH = 200
ALLOWED_HOSTS = ("raw.githubusercontent.com",)
FETCH_TIMEOUT_S = 20
LEDGER_TZ = ZoneInfo("America/Los_Angeles")

RECORD_HEADERS = [
    "Created At",
    "Request ID",
    "Holder Name",
    "Composition URL",
    "Farm Name",
    "State",
    "Country",
    "Year",
    "Landing Page",
    "Ledger URL",
    "Inputs Depleted",
    "Outputs Added Count",
    "SKU Mapping",
    "Telegram Log Row",
    "Result Log",
]

# (payload attribute, Currencies column letter, 0-based index, log label) -- GAS Step 5 order.
META_FIELDS = (
    ("landing_page", "E", 4, "E: set landing_page"),
    ("ledger_url", "F", 5, "F: set ledger"),
    ("farm_name", "G", 6, "G: set farm name"),
    ("state", "H", 7, "H: set state"),
    ("country", "I", 8, "I: set country"),
    ("year", "J", 9, "J: set year"),
)

_LINE_RE = re.compile(r"^-\s*(.+?)\s*:\s*(.*)$")
_FLOAT_PREFIX_RE = re.compile(r"^\s*[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?")


def _q(tab: str) -> str:
    return sheets.quoted_prefix(tab)


def _cell(row: list, idx: int) -> str:
    return str(row[idx]).strip() if 0 <= idx < len(row) and row[idx] is not None else ""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _now_ledger() -> str:
    return datetime.now(LEDGER_TZ).strftime("%m/%d/%Y %H:%M:%S")


def js_parse_float_or_zero(value) -> float:
    """``parseFloat(x) || 0``."""
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        return float(value) if value == value else 0.0
    match = _FLOAT_PREFIX_RE.match(str("" if value is None else value))
    return float(match.group(0)) if match else 0.0


def js_str(value) -> str:
    """JavaScript string concatenation of a value."""
    if value is None:
        return "undefined"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else repr(value)
    return str(value)


def _num(f: float) -> float | int:
    return int(f) if f.is_integer() else f


def is_settlement(text: str) -> bool:
    """Claim gate: the tag opens the message (GAS matches it anywhere; see claim())."""
    return str(text or "").lstrip().startswith(TAG)


@dataclass
class Payload:
    composition_url: str = ""
    holder_name: str = ""
    farm_name: str = ""
    state: str = ""
    country: str = ""
    year: str = ""
    landing_page: str = ""
    ledger_url: str = ""
    sku_mapping: str = ""
    deplete_inputs: bool = True
    add_output_locations: bool = True
    set_currencies_metadata: bool = True


def parse(text: str) -> Payload:
    """parsePostRepackagingCleanupPayload_ + the flag defaults of Step 1."""
    raw: dict[str, str] = {}
    for line in str(text or "").split("\n"):
        match = _LINE_RE.match(line.strip())
        if match:
            raw[match.group(1).strip()] = match.group(2).strip()

    def flag(label: str, default: str) -> bool:
        return (raw.get(label) or default).lower() != "false"

    return Payload(
        composition_url=raw.get("Composition URL", ""),
        holder_name=raw.get("Holder Name", ""),
        farm_name=raw.get("Farm Name", ""),
        state=raw.get("State", ""),
        country=raw.get("Country", ""),
        year=raw.get("Year", ""),
        landing_page=raw.get("Landing Page", ""),
        ledger_url=raw.get("Ledger URL", ""),
        sku_mapping=raw.get("SKU Mapping", ""),
        deplete_inputs=flag("Deplete Inputs", "true"),
        add_output_locations=flag("Add Output Locations", "true"),
        set_currencies_metadata=flag("Set Currencies Metadata", "true"),
    )


def resolve_sku(currency, mapping_json: str):
    """resolveSkuId_: first mapping key that is a substring of the currency (insertion order)."""
    if not mapping_json or not currency:
        return None
    try:
        mapping = json.loads(mapping_json)
        for key, sku in mapping.items():
            if key in str(currency):
                return sku
    except (ValueError, AttributeError):
        logger.warning("repackaging_settlement: SKU Mapping is not a JSON object")
    return None


def request_id(composition: dict, url: str) -> str:
    rid = composition.get("request_id")
    if rid:
        return js_str(rid)
    tail = url.split("/")[-1].replace(".json", "", 1) if url else ""
    return tail or "unknown"


@dataclass
class Plan:
    payload: Payload
    request_id: str = ""
    ledger_rows: list = field(default_factory=list)
    currency_cells: dict = field(default_factory=dict)  # "C12" -> value
    log: list = field(default_factory=list)
    errors: list = field(default_factory=list)
    record_row: list = field(default_factory=list)


def build_plan(
    payload: Payload,
    composition: dict,
    currencies: list,
    now: str,
    created_at: str,
    chat_row: int,
) -> Plan:
    """Pure Steps 3-6."""
    plan = Plan(payload=payload)
    holder, url = payload.holder_name, payload.composition_url
    inputs, outputs = composition["inputs"], composition["outputs"]

    def ledger(currency, signed: float, note: str) -> None:
        plan.ledger_rows.append(
            [now, f"{TAG} {note}", holder, _num(signed), "" if currency is None else currency]
        )

    if payload.deplete_inputs:
        for item in inputs:
            currency = item.get("currency")
            if item.get("line_kind") != "from_holder_inventory":
                plan.log.append(
                    f"Skipped input (not from_holder_inventory): {currency or 'unknown'}"
                )
                continue
            qty = js_parse_float_or_zero(item.get("quantity"))
            if qty <= 0:
                continue
            q, c = js_str(qty), js_str(currency)
            ledger(currency, -qty, f"consumed {q} {c} (holder {holder}, composition {url})")
            plan.log.append(f"Depleted {c} by {q} (substrate row appended, holder {holder})")

    if payload.add_output_locations:
        for item in outputs:
            currency = item.get("suggested_currency")
            units = js_parse_float_or_zero(item.get("units"))
            cost = js_parse_float_or_zero(item.get("unit_cost_usd"))
            if units <= 0:
                continue
            u, c, k = js_str(units), js_str(currency), js_str(cost)
            ledger(
                currency,
                units,
                f"produced {u} {c} @ ${k}/unit (holder {holder}, composition {url})",
            )
            plan.log.append(f"Added output: {c} x{u} @ ${k} (substrate row appended)")

    if payload.set_currencies_metadata:
        for item in outputs:
            want = js_str(item.get("suggested_currency")).strip()
            for i in range(1, len(currencies)):
                row = currencies[i]
                if _cell(row, 0) != want:
                    continue
                n = i + 1
                if _cell(row, 2) == "" or _cell(row, 2).upper() == "FALSE":
                    plan.currency_cells[f"C{n}"] = "TRUE"
                    plan.log.append(f"Currencies[{want}] C: set Serializable=TRUE")
                for attr, col, idx, label in META_FIELDS:
                    value = getattr(payload, attr)
                    if value and not _cell(row, idx):
                        plan.currency_cells[f"{col}{n}"] = value
                        plan.log.append(f"Currencies[{want}] {label}")
                if payload.sku_mapping:
                    sku = resolve_sku(want, payload.sku_mapping)
                    if sku and not _cell(row, 12):
                        plan.currency_cells[f"M{n}"] = sku
                        plan.log.append(f"Currencies[{want}] M: set SKU={js_str(sku)}")
                break

    plan.request_id = request_id(composition, url)
    plan.record_row = [
        created_at,
        plan.request_id,
        holder,
        url,
        payload.farm_name,
        payload.state,
        payload.country,
        payload.year,
        payload.landing_page,
        payload.ledger_url,
        len(inputs),
        len(outputs),
        payload.sku_mapping,
        chat_row,
        json.dumps(
            {"log": plan.log, "errors": plan.errors}, separators=(",", ":"), ensure_ascii=False
        ),
    ]
    return plan


# --- I/O -----------------------------------------------------------------------------------


def _allowed(url: str) -> bool:
    parts = urllib.parse.urlsplit(url)
    return parts.scheme == "https" and parts.hostname in ALLOWED_HOSTS


def fetch_composition(url: str) -> dict:
    """Step 2. Raises on a non-200, bad JSON or a schema without inputs/outputs arrays."""
    request = urllib.request.Request(url, headers={"User-Agent": "dao-protocol-edgar"})
    with urllib.request.urlopen(request, timeout=FETCH_TIMEOUT_S) as resp:  # noqa: S310 - host allowlisted
        if resp.status != 200:
            raise RuntimeError(f"composition fetch HTTP {resp.status}")
        composition = json.loads(resp.read().decode("utf-8"))
    if (
        not isinstance(composition, dict)
        or not isinstance(composition.get("inputs"), list)
        or not isinstance(composition.get("outputs"), list)
    ):
        raise RuntimeError("invalid composition JSON: missing inputs or outputs arrays")
    return composition


def _chat_log_tail() -> tuple[int, list, list]:
    col_a, col_r = sheets.batch_get(
        OPS_SHEET_ID, [f"{_q(CHAT_LOGS_TAB)}!A:A", f"{_q(CHAT_LOGS_TAB)}!R:R"]
    )
    start = max(1, len(col_a) - SCAN_BATCH)
    return start + 1, col_a[start:], col_r[start:]


def _chat_row(update_id: str) -> int | None:
    first, col_a, _ = _chat_log_tail()
    for i, a in enumerate(col_a):
        if _cell(a, 0) == update_id:
            return first + i
    return None


def _recorded(chat_row: int) -> bool:
    rows = sheets.get_values(OPS_SHEET_ID, f"{_q(RECORD_TAB)}!N2:N") or []
    return any(_cell(r, 0) == str(chat_row) for r in rows)


def claim(meta: IntakeMeta) -> None:
    """Writes nothing (the route stamps col R). Declines what native will not handle."""
    if not is_settlement(meta.text):
        raise NotApplicable("tag does not open the message")
    payload = parse(meta.text)
    if not payload.composition_url or not payload.holder_name:
        raise NotApplicable("missing Composition URL or Holder Name")
    if not _allowed(payload.composition_url):
        raise NotApplicable("composition URL is not on raw.githubusercontent.com")


def release(meta: IntakeMeta) -> None:
    first, col_a, col_r = _chat_log_tail()
    for i, a in enumerate(col_a):
        if _cell(a, 0) == meta.update_id:
            if _cell(col_r[i] if i < len(col_r) else [], 0) == PROCESSED_MARKER:
                sheets.update_cell_raw(OPS_SHEET_ID, f"{_q(CHAT_LOGS_TAB)}!R{first + i}", "")
            return
    logger.warning("repackaging_settlement: no intake row to release for %s", meta.update_id)


def open_claims() -> list[str]:
    """Edgar-stamped intake rows with no 'Repackaging Settlement' record (col N = row)."""
    first, col_a, col_r = _chat_log_tail()
    recorded = {
        _cell(r, 0) for r in (sheets.get_values(OPS_SHEET_ID, f"{_q(RECORD_TAB)}!N2:N") or [])
    }
    out = []
    for i, a in enumerate(col_a):
        update_id = _cell(a, 0)
        marked = _cell(col_r[i] if i < len(col_r) else [], 0) == PROCESSED_MARKER
        if marked and update_id.startswith("Edgar_") and str(first + i) not in recorded:
            out.append(update_id)
    return out


def handle(ctx: NativeContext) -> Plan:
    if TAG not in str(ctx.text or ""):
        raise NotApplicable("no settlement tag")
    payload = parse(ctx.text)
    if not payload.composition_url or not payload.holder_name:
        raise RuntimeError("Missing required fields: Composition URL and Holder Name")
    if not _allowed(payload.composition_url):
        raise NotApplicable("composition URL is not on raw.githubusercontent.com")
    meta = ctx.intake
    if meta is None and not ctx.dry_run:
        raise RuntimeError("repackaging_settlement: on-mode run without a claimed intake row")
    chat_row = _chat_row(meta.update_id) if meta else None
    if meta and chat_row is None:
        raise RuntimeError(f"intake row for {meta.update_id} not found")
    composition = fetch_composition(payload.composition_url)
    currencies = (
        sheets.get_values(MAIN_LEDGER_ID, f"{_q(CURRENCIES_TAB)}!A:M") or []
        if payload.set_currencies_metadata
        else []
    )
    plan = build_plan(payload, composition, currencies, _now_ledger(), _now_iso(), chat_row or 0)
    if ctx.dry_run:
        return plan
    if _recorded(chat_row):
        logger.info(
            "repackaging_settlement: row %s already recorded -- not booking twice", chat_row
        )
        return plan
    if plan.ledger_rows:
        sheets.append_rows(MAIN_LEDGER_ID, f"{_q(OFFCHAIN_TAB)}!A:E", plan.ledger_rows)
    # The inventory has moved: from here log, never raise (a release would re-book).
    if plan.currency_cells:
        try:
            sheets.batch_update(
                MAIN_LEDGER_ID,
                [
                    {"range": f"{_q(CURRENCIES_TAB)}!{a1}", "values": [[v]]}
                    for a1, v in plan.currency_cells.items()
                ],
                key_path=get_settings().google_sa_json_ledger,
            )
        except Exception as exc:
            logger.error(
                "repackaging_settlement: Currencies metadata not written (%s)", type(exc).__name__
            )
    try:
        sheets.append_row(OPS_SHEET_ID, f"{_q(RECORD_TAB)}!A:O", plan.record_row)
    except Exception as exc:
        logger.error(
            "repackaging_settlement: settlement record for row %s not written (%s)",
            chat_row,
            type(exc).__name__,
        )
    return plan


def dedupe_key(text: str) -> str:
    return parse(text).composition_url


SPEC = register(
    FlowSpec(
        name=FLOW,
        event_tags=(TAG,),
        spreadsheet_id=MAIN_LEDGER_ID,
        handler=handle,
        dedupe_key=dedupe_key,
        claim=claim,
        release=release,
        open_claims=open_claims,
        replaces_actions=(GAS_ACTION,),
        intake_marker=PROCESSED_MARKER,
    )
)
