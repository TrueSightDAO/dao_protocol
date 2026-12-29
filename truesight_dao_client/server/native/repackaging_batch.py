#!/usr/bin/env python3
"""[REPACKAGING BATCH EVENT] native in Edgar (KAN-302, W6a).

Port of ``agroverse-inventory/gas/repackaging-currency-ingest/Code.gs``
``processRepackagingBatchesFromTelegramChatLogs_`` + ``processBatchData_``
(?action=processRepackagingBatchesFromTelegramChatLogs). Per event:

  1. read ``- Request ID:`` and the ``- Batch Payload (base64 JSON):`` line, decode it;
     ``outputs[]`` must be non-empty and every output needs a ``suggested_currency``;
  2. skip when the request id is already on 'Currency Creation' col B (exact, or
     ``<id>#<n>``) -- the script's ONLY dedupe gate, so no claim is needed (no cron
     runs this script; it runs only when Edgar pings it, which a native success skips);
  3. append one 'Currency Creation' row per output (ops workbook):
     ``[iso, <id>#<idx>, suggested_currency, unit_cost_usd, holder, per-output JSON]``;
  4. append one 'Currencies' row per output (Main Ledger): A = currency, B = unit cost,
     N = raw request text, O = the composition JSON raw URL; then sort rows 2..last by
     col A with a grid ``sortRange`` (cells move, so col B formulas survive -- as
     ``Range.sort`` does);
  5. rebuild ``currencies.json`` and write ``currency-compositions/<id>.json`` in
     TrueSightDAO/agroverse-inventory (``DAO_PROTOCOL_GITHUB_PAT``).

Order and failure: step 3 IS the dedupe marker, so it goes first and a failure there
raises (the runner then pings Apps Script, which does the whole batch). After step 3
lands nothing raises -- a re-run would be refused as a duplicate either way, exactly as
in the script, whose later steps can also fail after step 3. Those failures are logged.

Deliberate differences:

* ``currencies.json`` is ordered by plain code-point sort, not ``localeCompare``: the
  daily ``sync_agroverse_currencies`` GitHub Action that owns that file writes it that
  way, so this keeps one order instead of flipping between two;
* the treasury-cache publisher is not pinged (Edgar holds no
  ``TREASURY_CACHE_PUBLISH_SECRET``); its 30-minute safety-net cron rebuilds the cache,
  as the script itself does when the secret is unset.

JavaScript formatting that reaches a sheet or a file is reproduced: ``Number#toFixed``
(exact value, ties away from zero), ``Number#toString``, string concatenation of
``undefined``/``null``, ``JSON.stringify`` (compact and 2-space).
"""

from __future__ import annotations

import base64
import json
import logging
import math
import re
import urllib.parse
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal

import requests

from ..config import get_settings
from ..sheets import base as sheets
from .base import FlowSpec, NativeContext, NotApplicable, register

logger = logging.getLogger("dao_protocol.native.repackaging_batch")

FLOW = "repackaging_batch"
TAG = "[REPACKAGING BATCH EVENT]"
GAS_ACTION = "processRepackagingBatchesFromTelegramChatLogs"

OPS_SHEET_ID = "1qbZZhf-_7xzmDTriaJVWj6OZshyQsFkdsAV8-pyzASQ"
MAIN_LEDGER_ID = "1GE7PUq-UT6x2rBN-Q2ksogbWpgyuh2SaxJyG_uEK6PU"
CC_TAB = "Currency Creation"
CURRENCIES_TAB = "Currencies"

COST_COL = 2  # B
RAW_COL = 14  # N
COMP_URL_COL = 15  # O

GH_OWNER = "TrueSightDAO"
GH_REPO = "agroverse-inventory"
GH_BRANCH = "main"
CURRENCIES_JSON_PATH = "currencies.json"
COMPOSITIONS_DIR = "currency-compositions"
GH_TIMEOUT_SECONDS = 30

_REQUEST_ID_RE = re.compile(r"- Request ID:\s*(\S+)")
_PAYLOAD_RE = re.compile(r"- Batch Payload \(base64 JSON\):\s*([A-Za-z0-9+/=]+)")


class _Undefined:
    """JavaScript ``undefined`` (a missing key), distinct from JSON ``null`` (None)."""

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return "undefined"


UNDEFINED = _Undefined()


# --- JavaScript semantics ------------------------------------------------------------------


def js_get(obj, key):
    """``obj.key``: a dict's value, else ``undefined``."""
    if isinstance(obj, dict) and key in obj:
        return obj[key]
    return UNDEFINED


def js_truthy(value) -> bool:
    if value is UNDEFINED or value is None or value is False:
        return False
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value != 0 and not (isinstance(value, float) and math.isnan(value))
    if isinstance(value, str):
        return value != ""
    return True


def js_or(*values):
    """``a || b || ...``: the first truthy operand, else the last."""
    for value in values[:-1]:
        if js_truthy(value):
            return value
    return values[-1]


def is_object(value) -> bool:
    """``v && typeof v === 'object'`` (arrays included)."""
    return isinstance(value, (dict, list))


def js_number_to_string(x: float) -> str:
    """``Number#toString()`` for a finite or non-finite double."""
    if isinstance(x, bool):
        return "true" if x else "false"
    if isinstance(x, int):
        if abs(x) < 10**21:
            return str(x)
        x = float(x)
    if math.isnan(x):
        return "NaN"
    if math.isinf(x):
        return "Infinity" if x > 0 else "-Infinity"
    if x == 0:
        return "0"
    sign = "-" if x < 0 else ""
    digits, exponent = _shortest_digits(abs(x))
    k = len(digits)
    n = exponent + k  # value = 0.<digits> * 10**n
    if k <= n <= 21:
        body = digits + "0" * (n - k)
    elif 0 < n <= 21:
        body = digits[:n] + "." + digits[n:]
    elif -6 < n <= 0:
        body = "0." + "0" * (-n) + digits
    else:
        e = n - 1
        mantissa = digits[0] + ("." + digits[1:] if k > 1 else "")
        body = f"{mantissa}e{'+' if e >= 0 else '-'}{abs(e)}"
    return sign + body


def _shortest_digits(x: float) -> tuple[str, int]:
    """(significant digits, exponent) of the shortest round-trip form: x = digits * 10**exp."""
    sign, digit_tuple, exponent = Decimal(repr(x)).as_tuple()
    digits = "".join(str(d) for d in digit_tuple)
    stripped = digits.rstrip("0")
    exponent += len(digits) - len(stripped)
    return stripped, exponent


def js_to_number(value) -> float:
    """``Number(value)`` for the JSON value types."""
    if value is UNDEFINED:
        return math.nan
    if value is None or value is False:
        return 0.0
    if value is True:
        return 1.0
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip()
        if text == "":
            return 0.0
        if text in ("Infinity", "+Infinity"):
            return math.inf
        if text == "-Infinity":
            return -math.inf
        if re.fullmatch(r"0[xX][0-9a-fA-F]+", text):
            return float(int(text, 16))
        if re.fullmatch(r"[+-]?(\d+\.?\d*|\.\d+)([eE][+-]?\d+)?", text):
            return float(text)
        return math.nan
    if isinstance(value, list):
        if not value:
            return 0.0
        if len(value) == 1:
            return js_to_number(js_string(value[0]))
        return math.nan
    return math.nan


def js_to_fixed(value, digits: int) -> str:
    """``Number(value).toFixed(digits)``: exact binary value, ties away from zero."""
    x = js_to_number(value)
    if math.isnan(x) or math.isinf(x) or abs(x) >= 1e21:
        return js_number_to_string(x)
    if x == 0:
        x = 0.0  # (-0).toFixed() has no sign: -0 < 0 is false
    quantum = Decimal(1).scaleb(-digits)
    return format(Decimal(x).quantize(quantum, rounding=ROUND_HALF_UP), "f")


def js_string(value) -> str:
    """``String(value)`` / ``'' + value``."""
    if value is UNDEFINED:
        return "undefined"
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return js_number_to_string(value)
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return ",".join("" if v is None else js_string(v) for v in value)
    return "[object Object]"


def js_json(value, indent: int | None = None, _level: int = 0) -> str:
    """``JSON.stringify(value[, null, indent])`` for parsed-JSON values."""
    if value is None or value is UNDEFINED:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
            return "null"
        return js_number_to_string(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    pad = "" if indent is None else "\n" + " " * (indent * (_level + 1))
    end = "" if indent is None else "\n" + " " * (indent * _level)
    colon = ":" if indent is None else ": "
    if isinstance(value, list):
        if not value:
            return "[]"
        parts = [js_json(v, indent, _level + 1) for v in value]
        return "[" + pad + ("," + pad).join(parts) + end + "]"
    items = [(k, v) for k, v in value.items() if v is not UNDEFINED]
    if not items:
        return "{}"
    parts = [
        json.dumps(str(k), ensure_ascii=False) + colon + js_json(v, indent, _level + 1)
        for k, v in items
    ]
    return "{" + pad + ("," + pad).join(parts) + end + "}"


# --- parse ---------------------------------------------------------------------------------


def is_batch_event(text: str) -> bool:
    """The script scans for the tag ANYWHERE in col G."""
    return TAG in (text or "")


def text_request_id(text: str) -> str:
    match = _REQUEST_ID_RE.search(text or "")
    return match.group(1).strip() if match else ""


def decode_payload(text: str) -> dict:
    match = _PAYLOAD_RE.search(text or "")
    if not match:
        raise NotApplicable("no Batch Payload line")
    return json.loads(base64.b64decode(match.group(1)).decode("utf-8", "replace"))


# --- plan ----------------------------------------------------------------------------------


@dataclass
class Plan:
    request_id: str = ""
    outcome: str = ""
    cc_rows: list = field(default_factory=list)
    currency_rows: list = field(default_factory=list)
    composition_path: str = ""
    composition_url: str = ""
    composition: dict = field(default_factory=dict)
    raw_request_text: str = ""
    results: dict = field(default_factory=dict)


def validate_outputs(data: dict) -> list:
    outputs = data.get("outputs") if isinstance(data, dict) else None
    if not isinstance(outputs, list) or not outputs:
        raise ValueError("outputs[] is required and must be non-empty")
    for i, o in enumerate(outputs):
        currency = js_get(js_or(o, {}), "suggested_currency")
        if not js_truthy(currency) or not js_string(currency).strip():
            raise ValueError(f"outputs[{i}].suggested_currency is required")
    return outputs


def sanitize(data: dict) -> dict:
    """``sanitizePayloadForSheets_``: never log the proof body to a sheet."""
    clone = json.loads(json.dumps(data))
    proof = clone.get("conversion_proof")
    if js_truthy(proof) and js_truthy(js_get(proof, "data_base64")):
        clone["conversion_proof"] = {
            "filename": js_or(js_get(proof, "filename"), None),
            "mime_type": js_or(js_get(proof, "mime_type"), None),
            "note": "body_stored_in_github_currency_compositions_json_only",
        }
    return clone


def per_output_payload(sanitized: dict, output, index: int) -> dict:
    return {
        "request_id": js_get(sanitized, "request_id"),
        "output_index": index,
        "output": output,
        "holder": {
            "key": js_or(js_get(sanitized, "holder_key"), None),
            "label": js_or(js_get(sanitized, "holder_label"), None),
        },
        "totals": js_or(js_get(sanitized, "totals"), None),
    }


def _arr(primary, fallback) -> list:
    if isinstance(primary, list):
        return primary
    return fallback if isinstance(fallback, list) else []


def _composition_of(data: dict):
    c = js_get(data, "composition")
    return c if is_object(c) else {}


def build_raw_request_text(data: dict, request_id: str, iso: str) -> str:
    """``buildRawRequestTextFromData_``."""
    c = _composition_of(data)
    holder_obj = js_get(c, "holder")
    holder = js_or(
        js_or(js_get(holder_obj, "label"), js_get(holder_obj, "key"))
        if js_truthy(holder_obj)
        else holder_obj,
        js_get(data, "holder_label"),
        js_get(data, "holder_key"),
        "(unset)",
    )
    inputs = _arr(js_get(data, "inputs"), js_get(c, "inputs"))
    outputs = _arr(js_get(data, "outputs"), js_get(c, "outputs"))
    totals = js_get(data, "totals")
    if not is_object(totals):
        totals = js_get(c, "totals") if is_object(js_get(c, "totals")) else {}

    def maybe_fixed(row, key, n):
        v = js_get(row, key) if js_truthy(row) else UNDEFINED
        return js_to_fixed(v, n) if v is not UNDEFINED and v is not None else "?"

    def maybe(row, key):
        v = js_get(row, key) if js_truthy(row) else UNDEFINED
        return js_string(v) if v is not UNDEFINED and v is not None else "?"

    lines = [f"[{request_id}] {iso}", f"Holder: {js_string(holder)}", "", "Inputs:"]
    for r in inputs:
        tag = " [custom]" if js_truthy(r) and js_get(r, "line_kind") == "custom" else ""
        currency = js_or(js_get(r, "currency") if js_truthy(r) else r, "?")
        lines.append(
            f"- {js_string(currency)}{tag} ({maybe(r, 'quantity')} × "
            f"${maybe_fixed(r, 'unit_cost_usd', 4)} = ${maybe_fixed(r, 'extended_cost_usd', 4)})"
        )
    subtotal = js_get(totals, "inputs_subtotal_usd")
    if subtotal is not UNDEFINED and subtotal is not None:
        lines.append("Inputs total: $" + js_to_fixed(subtotal, 4))
    lines += ["", "Outputs:"]
    for o in outputs:
        wd_obj = js_get(o, "weight_display") if js_truthy(o) else UNDEFINED
        if js_truthy(wd_obj):
            wd = js_string(js_get(wd_obj, "amount")) + " " + js_string(js_get(wd_obj, "unit"))
        else:
            grams = js_get(o, "weight_per_unit_grams") if js_truthy(o) else UNDEFINED
            wd = js_string(grams) + " g" if grams is not UNDEFINED and grams is not None else "?"
        currency = js_or(js_get(o, "suggested_currency") if js_truthy(o) else o, "?")
        lines.append(
            f"- {js_string(currency)} ({maybe(o, 'units')} × {wd} → "
            f"${maybe_fixed(o, 'unit_cost_usd', 4)}/unit, line ${maybe_fixed(o, 'line_total_usd', 4)})"
        )
    weight = js_get(totals, "total_output_weight_grams")
    if weight is not UNDEFINED and weight is not None:
        g = js_to_number(weight)
        lines.append(
            "Total finished weight: "
            + (js_to_fixed(g / 1000, 2) + " kg" if g >= 1000 else js_to_fixed(g, 1) + " g")
        )
    per_gram = js_get(totals, "cost_per_gram_usd")
    if per_gram is not UNDEFINED and per_gram is not None:
        lines.append("Cost per gram: $" + js_to_fixed(per_gram, 6))
    return "\n".join(lines)


def build_composition(data: dict, request_id: str, iso: str) -> dict:
    """``buildCanonicalComposition_``."""
    c = _composition_of(data)
    inputs = _arr(js_get(data, "inputs"), js_get(c, "inputs"))
    outputs = _arr(js_get(data, "outputs"), js_get(c, "outputs"))
    totals = js_get(data, "totals")
    if not is_object(totals):
        totals = js_get(c, "totals") if is_object(js_get(c, "totals")) else {}
    holder = js_get(c, "holder")
    if not is_object(holder):
        holder = {
            "key": js_or(js_get(data, "holder_key"), None),
            "label": js_or(js_get(data, "holder_label"), None),
        }
    schema = js_get(c, "schema_version")
    out = {
        "schema_version": js_to_number(schema)
        if schema is not UNDEFINED and schema is not None
        else 2,
        "request_id": request_id,
        "generated_at": iso,
        "source": "repackaging_currency_ingest",
        "event": js_string(js_or(js_get(data, "event"), "repackaging_batch_creation")),
        "holder": holder,
        "inputs": inputs,
        "outputs": outputs,
        "totals": totals,
        "raw_request_text": js_or(js_get(data, "raw_request_text"), None),
        "client": {
            "client_generated_at": js_or(
                js_get(c, "client_generated_at"), js_get(data, "client_generated_at"), None
            )
        },
    }
    proof = js_get(data, "conversion_proof")
    if is_object(proof) and js_truthy(js_get(proof, "data_base64")):
        out["proof_of_work"] = {
            "filename": js_or(js_get(proof, "filename"), "proof"),
            "mime_type": js_or(js_get(proof, "mime_type"), "application/octet-stream"),
            "data_base64": js_string(js_get(proof, "data_base64")),
        }
    return out


def composition_path(request_id: str) -> str:
    safe = re.sub(r"[^a-zA-Z0-9._-]", "_", request_id) or str(uuid.uuid4())
    return f"{COMPOSITIONS_DIR}/{safe}.json"


def raw_url(path: str) -> str:
    return f"https://raw.githubusercontent.com/{GH_OWNER}/{GH_REPO}/{GH_BRANCH}/{path.lstrip('/')}"


def _sheet_value(value):
    """A JSON value as ``appendRow`` stores it: undefined/null -> blank."""
    return "" if value is UNDEFINED or value is None else value


def build_plan(data: dict, iso: str) -> Plan:
    outputs = validate_outputs(data)
    rid = js_string(js_get(data, "request_id")) if js_truthy(js_get(data, "request_id")) else ""
    request_id = rid.strip() or str(uuid.uuid4())
    sanitized = sanitize(data)
    raw = js_get(data, "raw_request_text")
    raw_text = (js_string(raw) if js_truthy(raw) else "").strip() or build_raw_request_text(
        data, request_id, iso
    )
    c = _composition_of(data)
    holder_obj = js_get(c, "holder")
    holder = js_string(
        js_or(
            js_get(data, "holder_label"),
            js_get(data, "holder_key"),
            js_or(js_get(holder_obj, "label"), js_get(holder_obj, "key"))
            if js_truthy(holder_obj)
            else holder_obj,
            "",
        )
    ).strip()
    path = composition_path(request_id)
    url = raw_url(path)
    plan = Plan(
        request_id=request_id,
        outcome="recorded",
        composition_path=path,
        composition_url=url,
        composition=build_composition(data, request_id, iso),
        raw_request_text=raw_text,
    )
    for idx, o in enumerate(outputs):
        plan.cc_rows.append(
            [
                iso,
                f"{request_id}#{idx}",
                _sheet_value(js_get(o, "suggested_currency")),
                _sheet_value(js_get(o, "unit_cost_usd")),
                holder,
                js_json(per_output_payload(sanitized, o, idx)),
            ]
        )
        cost = js_get(o, "unit_cost_usd")
        number = js_to_number(cost) if cost is not UNDEFINED and cost is not None else math.nan
        plan.currency_rows.append(
            {
                "currency": _sheet_value(js_get(o, "suggested_currency")),
                "cost": None if math.isnan(number) else _plain_number(number),
                "raw": raw_text,
                "url": url,
            }
        )
    return plan


def _plain_number(x: float):
    return int(x) if x.is_integer() and abs(x) < 2**53 else x


# --- sheet I/O -----------------------------------------------------------------------------


def request_id_exists(request_id: str) -> bool:
    """``requestIdExists_``: col B equals the id, or starts with ``<id>#``."""
    if not request_id:
        return False
    target = str(request_id).strip()
    prefix = target + "#"
    for row in sheets.get_values(OPS_SHEET_ID, f"'{CC_TAB}'!B2:B") or []:
        cell = str(row[0]).strip() if row else ""
        if cell and (cell == target or cell.startswith(prefix)):
            return True
    return False


def _write_currencies(plan: Plan) -> int:
    """Append the rows (A:B, then N:O on the same rows) and sort the body by col A."""
    resp = sheets.append_rows(
        MAIN_LEDGER_ID,
        f"'{CURRENCIES_TAB}'!A:B",
        [[r["currency"], "" if r["cost"] is None else r["cost"]] for r in plan.currency_rows],
        key_path=get_settings().google_sa_json_ledger,
    )
    landed = sheets.appended_rows(resp)
    if len(landed) != len(plan.currency_rows):
        raise RuntimeError("Currencies append did not report its rows")
    sheets.batch_update(
        MAIN_LEDGER_ID,
        [
            {"range": f"'{CURRENCIES_TAB}'!N{row}:O{row}", "values": [[r["raw"], r["url"]]]}
            for row, r in zip(landed, plan.currency_rows)
        ],
        key_path=get_settings().google_sa_json_ledger,
    )
    values = sheets.get_values(MAIN_LEDGER_ID, f"'{CURRENCIES_TAB}'!A1:ZZ") or []
    last_row = len(values)
    last_col = max([len(r) for r in values] + [COST_COL, RAW_COL, COMP_URL_COL, 1])
    if last_row >= 2:
        sheets.sort_range(
            MAIN_LEDGER_ID,
            CURRENCIES_TAB,
            end_row_index=last_row,
            end_column_index=last_col,
            key_path=get_settings().google_sa_json_ledger,
        )
    return len(landed)


def currency_list() -> list[str]:
    """Col A body, trimmed and de-duplicated, code-point sorted (see module docstring)."""
    seen: set[str] = set()
    out = []
    for row in sheets.get_values(MAIN_LEDGER_ID, f"'{CURRENCIES_TAB}'!A2:A") or []:
        s = str(row[0]).strip() if row else ""
        if s and s not in seen:
            seen.add(s)
            out.append(s)
    return sorted(out)


# --- GitHub --------------------------------------------------------------------------------


def _encode_path(path: str) -> str:
    return "/".join(urllib.parse.quote(seg, safe="-_.!~*'()") for seg in path.split("/") if seg)


def put_github_json(path: str, message: str, obj) -> dict:
    """``putGitHubJsonAtPath_``: create or replace one JSON file on the branch."""
    pat = (get_settings().github_pat or "").strip()
    if not pat:
        return {"ok": False, "message": "PAT missing"}
    api = f"https://api.github.com/repos/{GH_OWNER}/{GH_REPO}/contents/{_encode_path(path)}"
    headers = {
        "Authorization": f"Bearer {pat}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    got = requests.get(api, headers=headers, params={"ref": GH_BRANCH}, timeout=GH_TIMEOUT_SECONDS)
    sha = None
    if got.status_code == 200:
        sha = (got.json() or {}).get("sha")
    elif got.status_code != 404:
        return {"ok": False, "message": f"GitHub GET failed: HTTP {got.status_code}"}
    body = {
        "message": message,
        "content": base64.b64encode(js_json(obj, indent=2).encode("utf-8")).decode("ascii"),
        "branch": GH_BRANCH,
    }
    if sha:
        body["sha"] = sha
    put = requests.put(api, headers=headers, json=body, timeout=GH_TIMEOUT_SECONDS)
    if put.status_code not in (200, 201):
        return {"ok": False, "message": f"GitHub PUT failed: HTTP {put.status_code}"}
    return {
        "ok": True,
        "message": "committed",
        "sha": ((put.json() or {}).get("content") or {}).get("sha"),
    }


# --- flow ----------------------------------------------------------------------------------


def _now_iso() -> str:
    now = datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def seen(text: str) -> bool:
    return request_id_exists(text_request_id(text))


def handle(ctx: NativeContext) -> Plan:
    if not is_batch_event(ctx.text):
        raise NotApplicable("no repackaging batch tag")
    text_id = text_request_id(ctx.text)
    if not text_id:
        raise NotApplicable("no Request ID")
    if request_id_exists(text_id):
        return Plan(request_id=text_id, outcome="duplicate")
    data = decode_payload(ctx.text)
    if not isinstance(data, dict):
        raise ValueError("Batch Payload is not a JSON object")
    if not js_truthy(data.get("request_id")):
        data["request_id"] = text_id
    iso = _now_iso()
    plan = build_plan(data, iso)
    if request_id_exists(plan.request_id):
        plan.outcome = "duplicate"
        return plan
    if ctx.dry_run:
        return plan

    # The dedupe marker: a failure here raises, and Apps Script does the whole batch.
    sheets.append_rows(OPS_SHEET_ID, f"'{CC_TAB}'!A:F", plan.cc_rows)

    # From here, log -- never raise: a re-run is refused as a duplicate either way.
    try:
        plan.results["currencies_rows_added"] = _write_currencies(plan)
    except Exception as exc:  # noqa: BLE001
        logger.error("repackaging_batch: %s Currencies write failed (%s)", plan.request_id, exc)
        plan.results["currencies_rows_added"] = 0
    try:
        listing = currency_list()
        plan.results["github"] = put_github_json(
            CURRENCIES_JSON_PATH,
            "chore(inventory): refresh currencies.json (repackaging ingest)",
            {
                "generatedAt": _now_iso(),
                "source": "repackaging_currency_ingest",
                "currencies": listing,
            },
        )
    except Exception as exc:  # noqa: BLE001
        plan.results["github"] = {"ok": False, "message": type(exc).__name__}
    try:
        plan.results["github_composition"] = put_github_json(
            plan.composition_path,
            f"chore(inventory): repackaging composition {plan.request_id}",
            plan.composition,
        )
    except Exception as exc:  # noqa: BLE001
        plan.results["github_composition"] = {"ok": False, "message": type(exc).__name__}
    for key in ("github", "github_composition"):
        if not plan.results[key].get("ok"):
            logger.error(
                "repackaging_batch: %s %s failed: %s",
                plan.request_id,
                key,
                plan.results[key].get("message"),
            )
    return plan


def dedupe_key(text: str) -> str:
    return text_request_id(text)


SPEC = register(
    FlowSpec(
        name=FLOW,
        event_tags=(TAG,),
        spreadsheet_id=MAIN_LEDGER_ID,
        handler=handle,
        seen=seen,
        dedupe_key=dedupe_key,
        replaces_actions=(GAS_ACTION,),
    )
)
