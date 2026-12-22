"""Native port of the ``daoForms`` GAS web app (KAN-306, R3).

Source of truth: ``web_app.js`` (scriptId
``1QtK-InsHH6SBtxoxc33-y4vQvuNkbhlkUi_9S1X-AaEgIlSlygM1iZtP``, tagged
``tdg_inventory_management/web_app.gs``), function ``doGet``.

That deployment is the one the DApp calls ``daoForms`` (``dapp_beta/routes.js:39``); the
same /exec URL is also hardcoded as a fallback in ``define_currency.html``,
``currency_conversion.html``, ``repackaging_planner.html`` and
``report_capital_injection.html`` -- four callers, not one.

Read endpoints ported, in the SAME dispatch order as the Apps Script:

    ?recipients
    ?list
    ?manager=<url-encoded name>       [&main_only=true]
    ?ledgers
    ?all_currencies
    ?currency_fields

Truthiness here is NOT the R2 ``=== "true"`` style. ``doGet`` tests ``e.parameter.X``
directly, so ANY non-empty value is truthy -- ``?list=0`` and ``?list=false`` both
list. The only exact comparison the script makes is ``main_only !== 'true'``, which is
kept as an exact comparison.

Two deliberate, fail-safe differences from GAS:

* ``getLedgerConfigsFromSheet`` resolves an unset Column AB by calling ``resolveRedirect``,
  which walks up to ten redirects and regexes JavaScript / meta redirects out of the
  response body. A read endpoint does not make outbound HTTP, so rows without a
  resolved URL are skipped instead.
* The external-ledger half (``getLedgerConfigsFromSheet``, ``augmentWithLedgers``,
  ``getManagersFromLedgers`` and the Balance-tab reads inside
  ``listAllCurrenciesAcrossLedgers``) crosses into OTHER spreadsheets and is its own unit
  (KAN-306 R3b). It sits behind the ``_providers`` seam below; until that lands,
  ``?ledgers`` answers ``[]``, ``?list`` omits external-ledger managers, and ``?manager``
  returns main-ledger rows only -- which is exactly what GAS returns for ``main_only=true``.
"""

from __future__ import annotations

import re
from typing import Any, Mapping
from urllib.parse import quote, unquote

from ..sheets import base as sheets

MAIN_LEDGER_ID = "1GE7PUq-UT6x2rBN-Q2ksogbWpgyuh2SaxJyG_uEK6PU"

INVENTORY_TAB = "offchain asset location"
CONTACT_TAB = "Contributors contact information"
CURRENCIES_TAB = "Currencies"

#: GAS ``getRange(5, 1, ...)`` -- both of these tabs carry the header on row 4.
DATA_START_ROW = 5
#: ``getRange(2, ...)`` on the Currencies tab -- header on row 1.
CURRENCIES_START_ROW = 2

#: GAS ``Range.getValues()`` returns raw values, so every read mirrors that.
UNFORMATTED = "UNFORMATTED_VALUE"

#: A..E: currency / manager / amount / unit cost / total value.
INVENTORY_LAST_COL = "E"
RECIPIENTS_LAST_COL = "A"
#: Currencies G..I: Farm / State / Country.
CURRENCY_FIELDS_FIRST_COL = "G"
CURRENCY_FIELDS_LAST_COL = "I"
#: Currencies A..K -- column K (index 10) is the weight in grams.
CURRENCY_WEIGHT_LAST_COL = "K"

RECIPIENTS_PARAM = "recipients"
LIST_PARAM = "list"
MANAGER_PARAM = "manager"
LEDGERS_PARAM = "ledgers"
ALL_CURRENCIES_PARAM = "all_currencies"
CURRENCY_FIELDS_PARAM = "currency_fields"
MAIN_ONLY_PARAM = "main_only"

#: The script's catch-all message, verbatim.
NO_PARAM_ERROR = (
    "Please specify ?list=true to list managers, ?manager=<key> to get assets, "
    "?recipients=true to list recipients, ?ledgers=true to list ledgers, "
    "?all_currencies=true to list all currencies, or ?currency_fields=true to list "
    "distinct farm/state/country values."
)

#: JS ``encodeURIComponent`` leaves these unescaped (the unreserved set plus !'()*).
_ENCODE_SAFE = "-_.!~*'()"

#: JS ``parseFloat`` reads a numeric PREFIX and ignores trailing junk; Python ``float()``
#: does not. This is the prefix matcher.
_FLOAT_PREFIX = re.compile(r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?")


#: Sheet error cells as the API spells them (``#VALUE!``, ``#REF!`` ...). ``getValues()``
#: hands the script the bare code; the Sheets API appends the human explanation.
SHEET_ERROR_CODES = (
    "#N/A",
    "#VALUE!",
    "#REF!",
    "#NAME?",
    "#NUM!",
    "#DIV/0!",
    "#NULL!",
    "#SPILL!",
    "#CALC!",
    "#ERROR!",
)

#: What may follow an error code in the API's "code (explanation)" form.
_ERROR_CODE_FOLLOWERS = (" ", "(", ":", ",", "\n", "\t")


def _sheet_error_code(text: str) -> str:
    """Reduce ``"#VALUE! (Unable to parse ...)"`` to the bare ``#VALUE!``.

    GAS reads cells through ``Range.getValues()``, which returns the error CODE and
    nothing else, so that is what the script puts in its payload -- and what a manager
    name coming from a broken formula cell looks like in the live response.
    """
    for code in SHEET_ERROR_CODES:
        if text == code:
            return code
        if text.startswith(code) and text[len(code) : len(code) + 1] in _ERROR_CODE_FOLLOWERS:
            return code
    return text


def _a1(tab: str, body: str) -> str:
    """Quote a tab title into an A1 range.

    GAS reaches tabs through ``getSheetByName`` and never quotes anything; the Sheets API
    needs the title quoted, and an apostrophe INSIDE a title must be doubled.
    """
    return "'" + tab.replace("'", "''") + "'!" + body


def _s(value: Any) -> str:
    """GAS ``(v || '').toString()`` -- null, '' AND numeric 0 all collapse to ''."""
    if value is None or value is False:
        return ""
    if isinstance(value, bool):
        return "true"
    if isinstance(value, (int, float)) and value == 0:
        return ""
    if isinstance(value, str):
        return _sheet_error_code(value)
    return str(value)


def _cell(row: list, index: int) -> str:
    """``row[index] || ''`` -- a ragged Sheets row must not raise IndexError."""
    if index < 0 or index >= len(row):
        return ""
    return _s(row[index])


def _raw(row: list, index: int) -> Any:
    """``row[index]`` with a missing-index fallback, keeping the value unformatted."""
    if index < 0 or index >= len(row):
        return None
    return row[index]


def _flag(params: Mapping[str, Any], key: str) -> bool:
    """``if (e.parameter.key)`` -- ANY non-empty value is truthy, ``?list=0`` included."""
    return bool(_s(params.get(key)))


def _jsnum(value: Any) -> Any:
    """Render an integral float as an ``int``.

    JS has one number type and ``JSON.stringify(150.0)`` is ``150``, so a Python ``150.0``
    on the wire would break byte parity with the Apps Script. The promotion stops at 1e21,
    where JS switches to exponent notation and a Python int would also be unbounded.
    """
    if isinstance(value, bool) or not isinstance(value, float):
        return value
    if value.is_integer() and abs(value) < 1e21:
        return int(value)
    return value


def _parse_float(raw: Any) -> float | None:
    """JS ``parseFloat`` + ``isNaN``: a numeric prefix, else None.

    An integral result comes back as an ``int`` -- see :func:`_jsnum`.
    """
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return _jsnum(float(raw))
    match = _FLOAT_PREFIX.match(str(raw).strip())
    return _jsnum(float(match.group(0))) if match else None


def _encode(name: str) -> str:
    """JS ``encodeURIComponent``."""
    return quote(name, safe=_ENCODE_SAFE)


def _error_message(exc: Exception) -> str:
    text = str(exc).strip()
    return text if text else type(exc).__name__


def _read_inventory_rows() -> list:
    """``getRange(5, 1, lastRow - 4, 5)`` -- A5:E, raw."""
    return sheets.get_values(
        MAIN_LEDGER_ID,
        _a1(INVENTORY_TAB, f"A{DATA_START_ROW}:{INVENTORY_LAST_COL}"),
        value_render_option=UNFORMATTED,
    )


def _read_contact_rows() -> list:
    """``getRange(5, 1, lastRow - 4, 1)`` on the contact tab -- A5:A, raw."""
    return sheets.get_values(
        MAIN_LEDGER_ID,
        _a1(CONTACT_TAB, f"{RECIPIENTS_LAST_COL}{DATA_START_ROW}:{RECIPIENTS_LAST_COL}"),
        value_render_option=UNFORMATTED,
    )


def _read_currency_field_rows() -> list:
    """``getRange(2, 7, lastRow - 1, 3)`` -- Currencies G2:I, raw."""
    return sheets.get_values(
        MAIN_LEDGER_ID,
        _a1(
            CURRENCIES_TAB,
            f"{CURRENCY_FIELDS_FIRST_COL}{CURRENCIES_START_ROW}:{CURRENCY_FIELDS_LAST_COL}",
        ),
        value_render_option=UNFORMATTED,
    )


def _read_currency_rows() -> list:
    """``getRange(2, 1, lastRow - 1, 11)`` -- Currencies A2:K, raw."""
    return sheets.get_values(
        MAIN_LEDGER_ID,
        _a1(CURRENCIES_TAB, f"A{CURRENCIES_START_ROW}:{CURRENCY_WEIGHT_LAST_COL}"),
        value_render_option=UNFORMATTED,
    )


class NullProviders:
    """Stand-in until ``dao_forms_providers`` lands (KAN-306 R3b).

    The external-ledger helpers cross into other spreadsheets, which is its own unit.
    Until they are wired these hooks answer empty -- the same reply GAS gives when the
    Shipment Ledger Listing has no resolved URLs.
    """

    def get_ledger_configs(self) -> list:
        """``getLedgerConfigsFromSheet`` -- one dict per usable ledger row."""
        return []

    def get_managers_from_ledgers(self) -> list:
        """``getManagersFromLedgers`` -- manager names found in external Balance tabs."""
        return []

    def get_ledger_asset_rows(self, config: Mapping[str, Any]) -> list:
        """Balance-tab rows of one ledger as ``(asset_name, quantity)`` pairs."""
        return []

    def augment_with_ledgers(self, manager_name: str, result: list) -> None:
        """Append that manager's external-ledger holdings to ``result`` in place."""
        return None


_providers: Any = NullProviders()


def set_providers(providers: Any) -> Any:
    """Install the external-ledger provider. Returns the previous one."""
    global _providers
    previous = _providers
    _providers = providers
    return previous


def list_recipients() -> list:
    """``?recipients`` -- deduped contributor names from the contact tab."""
    seen: dict = {}
    recipients: list = []
    for row in _read_contact_rows():
        name = _cell(row, 0)
        if not name or seen.get(name):
            continue
        seen[name] = True
        recipients.append({"key": _encode(name), "name": name})
    return recipients


def list_managers() -> list:
    """``?list`` -- unique inventory managers: main ledger first, then external ones."""
    seen: dict = {}
    managers: list = []
    for row in _read_inventory_rows():
        name = _cell(row, 1)
        if not name or seen.get(name):
            continue
        seen[name] = True
        managers.append({"key": _encode(name), "name": name})
    for raw_name in _providers.get_managers_from_ledgers():
        name = _s(raw_name)
        if not name or seen.get(name):
            continue
        seen[name] = True
        managers.append({"key": _encode(name), "name": name})
    return managers


def list_assets(manager_key: Any, main_only: bool = False) -> list:
    """``?manager=<key>`` -- that manager's holdings, optionally main-ledger only.

    The key arrives URL-encoded and ``doGet`` calls ``decodeURIComponent`` on it, so this
    unquotes a second time (the DApp encodes the name before handing it over).
    """
    manager_name = unquote(_s(manager_key))
    result: list = []
    for row in _read_inventory_rows():
        if _cell(row, 1) != manager_name:
            continue
        item: dict = {"currency": _raw(row, 0), "amount": _jsnum(_raw(row, 2))}
        unit_cost = _parse_float(_raw(row, 3))
        if unit_cost is not None:
            item["unit_cost"] = unit_cost
        total_value = _parse_float(_raw(row, 4))
        if total_value is not None:
            item["total_value"] = total_value
        result.append(item)
    if not main_only:
        _providers.augment_with_ledgers(manager_name, result)
    return result


def list_ledgers() -> list:
    """``?ledgers`` -- ledger name + View Ledger URL from the Shipment Ledger Listing."""
    return [
        {
            "ledger_name": config.get("ledger_name"),
            "ledger_url": config.get("ledger_url"),
        }
        for config in _providers.get_ledger_configs()
    ]


def _currency_weight(currency_name: str) -> float | None:
    """``getCurrencyWeight`` -- column K of the Currencies tab, case-insensitive."""
    wanted = currency_name.lower()
    for row in _read_currency_rows():
        if _cell(row, 0).strip().lower() != wanted:
            continue
        weight = _parse_float(_raw(row, 10))
        return weight if weight and weight > 0 else None
    return None


def _currency_bucket(name: str, ledger_url: str) -> dict:
    """The per-currency skeleton, with the weight resolved once from the Currencies tab."""
    return {
        "product_name": name,
        "product_image": "",
        "landing_page": "",
        "ledger": ledger_url,
        "farm_name": "",
        "state": "",
        "country": "",
        "year": "",
        "unit_weight_g": _currency_weight(name),
        "total_quantity": 0.0,
        "ledger_quantities": {},
    }


def list_all_currencies() -> dict:
    """``?all_currencies`` -- every currency with stock, sorted by total quantity desc."""
    quantities: dict = {}

    for row in _read_inventory_rows():
        name = _s(_raw(row, 0))
        quantity = _parse_float(_raw(row, 2)) or 0.0
        if not name or quantity <= 0:
            continue
        bucket = quantities.get(name)
        if bucket is None:
            bucket = _currency_bucket(name, "")
            quantities[name] = bucket
        # The main inventory tab is not a ledger, so it feeds total_quantity only.
        bucket["total_quantity"] += quantity

    for config in _providers.get_ledger_configs():
        ledger_name = _s(config.get("ledger_name"))
        ledger_url = _s(config.get("ledger_url"))
        for raw_asset, raw_quantity in _providers.get_ledger_asset_rows(config):
            name = _s(raw_asset)
            quantity = _parse_float(raw_quantity) or 0.0
            if not name or quantity <= 0:
                continue
            bucket = quantities.get(name)
            if bucket is None:
                bucket = _currency_bucket(name, ledger_url)
                quantities[name] = bucket
            bucket["total_quantity"] += quantity
            per_ledger = bucket["ledger_quantities"]
            per_ledger[ledger_name] = per_ledger.get(ledger_name, 0.0) + quantity

    # JS numbers carry no int/float distinction, so normalise the sums before they go out.
    for bucket in quantities.values():
        bucket["total_quantity"] = _jsnum(bucket["total_quantity"])
        bucket["ledger_quantities"] = {
            name: _jsnum(value) for name, value in bucket["ledger_quantities"].items()
        }

    # GAS re-filters ``total_quantity > 0`` here, but every bucket that exists has had at
    # least one positive quantity added to it, so that filter is provably always true.
    currencies = sorted(quantities.values(), key=lambda item: item["total_quantity"], reverse=True)
    return {
        "status": "success",
        "data": {
            "action": "all_currencies",
            "currencies": currencies,
            "total_currencies": len(currencies),
        },
    }


def list_currency_fields() -> dict:
    """``?currency_fields`` -- distinct Farm / State / Country from Currencies G:I."""
    farms: dict = {}
    states: dict = {}
    countries: dict = {}
    for row in _read_currency_field_rows():
        farm = _cell(row, 0).strip()
        state = _cell(row, 1).strip()
        country = _cell(row, 2).strip()
        if farm:
            farms[farm] = True
        if state:
            states[state] = True
        if country:
            countries[country] = True
    return {
        "action": "currency_fields",
        "farms": sorted(farms, key=str.lower),
        "states": sorted(states, key=str.lower),
        "countries": sorted(countries, key=str.lower),
    }


def _run(fn, *args: Any) -> Any:
    """Call a reader, turning a raised Sheets error into the script's error shape."""
    try:
        return fn(*args)
    except Exception as exc:  # noqa: BLE001 -- mirrors the script's catch-all
        return {"status": "error", "message": _error_message(exc)}


def handle_query(params: Mapping[str, Any] | None = None) -> Any:
    """Dispatch a GET query exactly as ``doGet`` does."""
    p = params or {}
    if _flag(p, RECIPIENTS_PARAM):
        return _run(list_recipients)
    if _flag(p, LIST_PARAM):
        return _run(list_managers)
    if _flag(p, MANAGER_PARAM):
        return _run(list_assets, p.get(MANAGER_PARAM), p.get(MAIN_ONLY_PARAM) == "true")
    if _flag(p, LEDGERS_PARAM):
        return _run(list_ledgers)
    if _flag(p, ALL_CURRENCIES_PARAM):
        return _run(list_all_currencies)
    if _flag(p, CURRENCY_FIELDS_PARAM):
        return _run(list_currency_fields)
    return {"error": NO_PARAM_ERROR}
