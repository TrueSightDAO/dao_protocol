"""The external-ledger provider for the native ``daoForms`` port (KAN-306 R3b).

Fills the ``_providers`` seam in :mod:`dao_forms` with the four Apps Script helpers that
cross into OTHER spreadsheets:

==========================  ==============================================================
GAS function                what it reads
==========================  ==============================================================
``getLedgerConfigsFromSheet``  Main Ledger ``Shipment Ledger Listing`` A:AB -> one config per
                               ledger whose resolved URL is a Google Sheet
``getManagersFromLedgers``  each ledger's ``Balance`` tab, manager column H from row 6
``augmentWithLedgers``      that tab again, filtered to the requested manager, priced from
                            ``Currencies`` column B via ``resolveAglUnitCost_``
``getCurrenciesUnitCostMap_``  ``Currencies`` A:B, name -> ``parseFloat`` of column B
==========================  ==============================================================

**Stateless on purpose.** GAS caches the Currencies map in a module global that lives for
exactly one *execution* (one HTTP call), and re-reads every other sheet per call. These
methods hold no instance state, so a single shared instance behaves the same way and no
stale ledger config can outlive a request.

**The one branch not ported.** ``resolveRedirect`` falls back to walking up to ten HTTP
redirects and regexing ``window.location`` / ``<meta refresh>`` out of the response body.
A read endpoint does not make outbound HTTP; only the in-sheet Column L -> Column AB lookup
is kept. Measured on live data, none of the 20 named rows in ``Shipment Ledger Listing``
has Column AB blank while Column L is set, so the dropped branch is unreachable today.

**Ragged rows are padded, not treated as missing.** ``Range.getValues()`` always returns a
full-width row with ``''`` for empty cells, while the Sheets API trims trailing blanks --
so every read here pads back out to the requested width before indexing. Without that,
an empty cell would arrive as a short row and a ``None`` would leak into
``"[AGL15] None"`` where GAS produces ``"[AGL15] "``.
"""

from __future__ import annotations

import re
import logging
from typing import Any

from ..sheets import base as sheets
from .dao_forms import (
    CURRENCIES_START_ROW,
    CURRENCIES_TAB,
    MAIN_LEDGER_ID,
    UNFORMATTED,
    _a1,
    _cell,
    _jsnum,
    _parse_float,
    _s,
)

log = logging.getLogger(__name__)

SHIPMENT_LEDGER_LISTING_TAB = "Shipment Ledger Listing"
LEDGER_SHEET_NAME = "Balance"
LEDGER_RECORD_START_ROW = 6
LEDGER_MANAGER_COLUMN = "H"
LEDGER_QUANTITY_COLUMN = "I"
LEDGER_ASSET_COLUMN = "J"

#: ``getRange(2, 1, ..., 28)`` -- the listing header is on row 1, A..AB.
SHIPMENT_START_ROW = 2
SHIPMENT_LAST_COL = "AB"

#: Column offsets inside a Shipment Ledger Listing row.
NAME_OFFSET = 0
VIEW_URL_OFFSET = 10  # K -- the truesight.me "View Ledger" link
CONTRACT_OFFSET = 11  # L -- unresolved URL
RESOLVED_OFFSET = 27  # AB -- resolved Google Sheets URL

#: GAS gates every ledger row on this substring before calling ``openByUrl``.
SPREADSHEET_HOST = "docs.google.com/spreadsheets"

_SPREADSHEET_ID_RE = re.compile(r"/spreadsheets/d/([A-Za-z0-9_-]+)")


def column_number(letter: str) -> int:
    """GAS ``letterToColumn``: 'H' -> 8, 'AB' -> 28."""
    number = 0
    for char in letter:
        number = number * 26 + (ord(char) - ord("A") + 1)
    return number


def column_letter(number: int) -> str:
    """Inverse of :func:`column_number` -- 8 -> 'H', 28 -> 'AB'."""
    letters = ""
    while number > 0:
        number, remainder = divmod(number - 1, 26)
        letters = chr(ord("A") + remainder) + letters
    return letters


def spreadsheet_id(url: str) -> str:
    """``SpreadsheetApp.openByUrl`` reduced to the id -- '' when the URL is not one."""
    match = _SPREADSHEET_ID_RE.search(url or "")
    return match.group(1) if match else ""


def pad(row: list, width: int) -> list:
    """Put back the trailing blank cells the Sheets API trims off a row."""
    values = list(row)
    if len(values) < width:
        values.extend([""] * (width - len(values)))
    return values


def _as_number(value: Any) -> float | int | None:
    """GAS ``typeof v === 'number' && !isNaN(v)`` -- a numeric *string* is not a number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return _jsnum(value)


def resolve_unit_cost(costs: dict, prefixed_name: str, asset_name: Any) -> Any:
    """``resolveAglUnitCost_`` -- the prefixed name first, then the bare asset name."""
    if prefixed_name in costs:
        return costs[prefixed_name]
    bare = "" if asset_name is None else str(asset_name).strip()
    if bare and bare in costs:
        return costs[bare]
    return None


class DaoFormsProviders:
    """The real provider installed into :mod:`dao_forms` (replaces ``NullProviders``)."""

    def __init__(self, spreadsheet_id_: str = MAIN_LEDGER_ID) -> None:
        self.spreadsheet_id = spreadsheet_id_

    # -- Shipment Ledger Listing -------------------------------------------------
    def shipment_rows(self) -> list:
        """``getRange(2, 1, lastRow - 1, 28)`` -- the listing, raw."""
        return sheets.get_values(
            self.spreadsheet_id,
            _a1(SHIPMENT_LEDGER_LISTING_TAB, f"A{SHIPMENT_START_ROW}:{SHIPMENT_LAST_COL}"),
            value_render_option=UNFORMATTED,
        )

    def _resolve_in_rows(self, url: str, rows: list) -> str:
        """The in-sheet half of ``resolveRedirect``: Column L match -> its Column AB."""
        wanted = _s(url).strip()
        if not wanted:
            return ""
        for row in rows:
            if _cell(row, CONTRACT_OFFSET).strip() != wanted:
                continue
            resolved = _cell(row, RESOLVED_OFFSET).strip()
            if resolved:
                return resolved
        return ""

    def resolve_redirect(self, url: str) -> str:
        """``resolveRedirect`` without the outbound-HTTP fallback (see the module docstring).

        GAS wraps the whole function in try/catch and answers ``''``, so a sheets failure
        must not escape here either.
        """
        try:
            return self._resolve_in_rows(url, self.shipment_rows())
        except Exception:  # noqa: BLE001 -- GAS catch-all inside resolveRedirect
            return ""

    def get_ledger_configs(self) -> list:
        """``getLedgerConfigsFromSheet`` -- one config per usable ledger row.

        GAS puts the whole function inside one try/catch and answers ``[]`` on any failure,
        so a listing read that raises degrades ``?ledgers`` to ``[]`` instead of erroring.
        """
        try:
            return self._read_ledger_configs()
        except Exception:  # noqa: BLE001 -- GAS catch-all around the whole listing
            return []

    def _read_ledger_configs(self) -> list:
        rows = self.shipment_rows()
        configs = []
        for row in rows:
            ledger_name = _cell(row, NAME_OFFSET).strip()
            # GAS skips blank names and the placeholder '0'.
            if not ledger_name or ledger_name == "0":
                continue
            resolved = _cell(row, RESOLVED_OFFSET).strip()
            contract = _cell(row, CONTRACT_OFFSET).strip()
            spreadsheet_url = resolved
            if not spreadsheet_url and contract:
                spreadsheet_url = self._resolve_in_rows(contract, rows)
            # Only rows pointing at a Google Sheet are usable.
            if not spreadsheet_url or SPREADSHEET_HOST not in spreadsheet_url:
                continue
            view_url = _cell(row, VIEW_URL_OFFSET).strip()
            configs.append(
                {
                    "ledger_name": ledger_name,
                    "ledger_url": view_url or spreadsheet_url,
                    "ledger_spreadsheet_url": spreadsheet_url,
                    "sheet_name": LEDGER_SHEET_NAME,
                    "manager_names_column": LEDGER_MANAGER_COLUMN,
                    "asset_name_column": LEDGER_ASSET_COLUMN,
                    "asset_quantity_column": LEDGER_QUANTITY_COLUMN,
                    "record_start_row": LEDGER_RECORD_START_ROW,
                }
            )
        return configs

    # -- one ledger's Balance tab -------------------------------------------------
    def _balance_columns(self, config: dict) -> tuple:
        """The manager / asset / quantity column numbers and the offsets they sit at."""
        manager = column_number(_s(config.get("manager_names_column")) or LEDGER_MANAGER_COLUMN)
        asset = column_number(_s(config.get("asset_name_column")) or LEDGER_ASSET_COLUMN)
        quantity = column_number(_s(config.get("asset_quantity_column")) or LEDGER_QUANTITY_COLUMN)
        first = min(manager, asset, quantity)
        width = max(manager, asset, quantity) - first + 1
        return first, width, (manager - first, asset - first, quantity - first)

    def balance_rows(self, config: dict) -> list:
        """``Balance`` rows as ``(manager, asset, quantity)`` triples.

        GAS issues three single-column ``getRange`` calls over the same row span; one
        bounding read returns the same cells with the rows already aligned. Each triple
        carries raw cell values, ``''`` for an empty cell -- exactly what ``getValues()``
        hands the script.
        """
        url = _s(config.get("ledger_spreadsheet_url")) or _s(config.get("ledger_url"))
        ledger_id = spreadsheet_id(url)
        if not ledger_id:
            return []
        first, width, (manager_at, asset_at, quantity_at) = self._balance_columns(config)
        start_row = int(config.get("record_start_row") or LEDGER_RECORD_START_ROW)
        tab = _s(config.get("sheet_name")) or LEDGER_SHEET_NAME
        rows = sheets.get_values(
            ledger_id,
            _a1(tab, f"{column_letter(first)}{start_row}:{column_letter(first + width - 1)}"),
            value_render_option=UNFORMATTED,
        )
        triples = []
        for row in rows:
            padded = pad(row, width)
            triples.append((padded[manager_at], padded[asset_at], padded[quantity_at]))
        return triples

    def get_managers_from_ledgers(self) -> list:
        """``getManagersFromLedgers`` -- unique manager names across every ledger."""
        names: list = []
        seen: set = set()
        for config in self.get_ledger_configs():
            try:
                triples = self.balance_rows(config)
            except Exception:  # noqa: BLE001 -- GAS try/catch per ledger: skip that ledger
                continue
            for manager, _asset, _quantity in triples:
                if manager and manager not in seen:
                    seen.add(manager)
                    names.append(manager)
        return names

    def get_ledger_asset_rows(self, config: dict) -> list:
        """The ``(asset, quantity)`` pairs ``listAllCurrenciesAcrossLedgers`` aggregates.

        GAS wraps every ledger in try/catch and, when ``getSheetByName`` comes back null,
        logs and returns: one unusable ledger must never cost the whole ``?all_currencies``
        reply. Three live ledgers have no ``Balance`` tab at all (AGL1 keeps ``batch #1 -
        balance``, AGL3 has no balance tab, and MAIN is the main ledger), and the Sheets API
        answers a range on a missing tab with HTTP 400 ``Unable to parse range`` -- so the
        skip has to be here, per ledger, exactly like the script.
        """
        try:
            return [(asset, quantity) for _manager, asset, quantity in self.balance_rows(config)]
        except Exception as exc:  # noqa: BLE001 -- GAS try/catch per ledger: skip that ledger
            log.warning("dao_forms: skipping ledger %s: %s", _s(config.get("ledger_name")), exc)
            return []

    # -- pricing -------------------------------------------------------------------
    def currencies_unit_cost_map(self) -> dict:
        """``getCurrenciesUnitCostMap_`` -- Currencies A:B, name -> ``parseFloat`` of B."""
        rows = sheets.get_values(
            self.spreadsheet_id,
            _a1(CURRENCIES_TAB, f"A{CURRENCIES_START_ROW}:B"),
            value_render_option=UNFORMATTED,
        )
        costs: dict = {}
        for row in rows:
            name, cost = pad(row, 2)[:2]
            if name is None:
                continue
            key = str(name).strip()
            if not key:
                continue
            if cost == "" or cost is None:
                continue
            parsed = _parse_float(cost)
            if parsed is not None:
                costs[key] = parsed
        return costs

    def augment_with_ledgers(self, manager_name: str, result: list) -> None:
        """``augmentWithLedgers`` -- append this manager's external-ledger holdings.

        The Currencies map is read ONCE per call, mirroring the script's per-execution
        ``_currenciesUnitCostMapCache``. ``total_value`` is ``null`` unless both the unit
        cost and a genuinely numeric quantity are available.
        """
        costs = self.currencies_unit_cost_map()
        for config in self.get_ledger_configs():
            try:
                triples = self.balance_rows(config)
            except Exception:  # noqa: BLE001 -- GAS try/catch per ledger: skip that ledger
                continue
            for manager, asset, quantity in triples:
                if manager != manager_name:
                    continue
                prefixed = f"[{config['ledger_name']}] {asset}"
                unit_cost = resolve_unit_cost(costs, prefixed, asset)
                number = _as_number(quantity)
                total_value = (
                    _jsnum(number * unit_cost)
                    if unit_cost is not None and number is not None
                    else None
                )
                result.append(
                    {
                        "currency": prefixed,
                        "amount": _jsnum(quantity),
                        "unit_cost": unit_cost,
                        "total_value": total_value,
                    }
                )
