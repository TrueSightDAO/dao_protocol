#!/usr/bin/env python3
"""Native Edgar read endpoint for the GAS ``assetVerify`` web app (KAN-306 / R1).

Port of ``web_app.js`` in tokenomics
``google_app_scripts/1rLl94jQ9tDYdRvudnP0prPY5SEjvM07R4gPs6-vRyZEpSJhUqbiE3CZY``
(deployment ``AKfycbygmwRbyqse-...-eCsvVs7`` -- the URL dapp_beta ``routes.js`` maps to
``Routes.gas.assetVerify``).  Query form served here: ``?signature=<pubkey>[&full=true]``.

Faithful quirks pinned by tests:

* ``full`` is compared to the exact string ``"true"`` -- ``full=1`` is NOT full.
* contact-sheet match is column R only; digital-signatures match is column E only.
* a digital-signatures match WRITES ``yyyyMMdd HH:MM:SS`` into column C of that row even
  when its status is not ACTIVE -- this read endpoint mutates the sheet (GAS does the same).
* a missing voting-weight row is detected with a sentinel, so a cell holding ``""`` still
  counts as FOUND (JS ``votingRights === null``).
* ``asset_per_circulated_voting_right`` divides the UNROUNDED total, then rounds.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from ..sheets import base as sheets

MAIN_LEDGER_ID = "1GE7PUq-UT6x2rBN-Q2ksogbWpgyuh2SaxJyG_uEK6PU"
CONTACT_TAB = "Contributors contact information"
VOTING_TAB = "Contributors voting weight"
LEDGER_TAB = "Ledger history"
SIGNATURES_TAB = "Contributors Digital Signatures"

CONTACT_NAME_COL = 0  # column A
CONTACT_SIGNATURE_COL = 17  # column R
SIG_NAME_COL = 0  # column A
SIG_STAMP_COL = "C"  # column C -- the timestamp column the Apps Script writes
SIG_STATUS_COL = 3  # column D
SIG_SIGNATURE_COL = 4  # column E
VOTING_NAME_COL = 2  # column C
VOTING_RIGHTS_COL = 7  # column H

SHEET_TZ = ZoneInfo("America/Los_Angeles")  # Session.getScriptTimeZone() of the project

MISSING_SIGNATURE_ERROR = "Signature parameter missing"
NOT_FOUND_ERROR = "No matching signature found in either sheet"
NOT_ACTIVE_ERROR = "Signature found but status is not ACTIVE in digital signatures sheet"
NO_VOTING_ERROR = "No matching contributor found in voting weight sheet"

_MISSING = object()  # JS ``=== null`` sentinel: a cell holding "" is a FOUND value


@dataclass(frozen=True)
class Holdings:
    """The four numbers ``?full=true`` needs (three external providers)."""

    off_chain_assets_usd: float
    usdt_vault_usd: float
    agl_investments_usd: float
    usd_provisions_for_cash_out: float


@dataclass(frozen=True)
class LedgerRows:
    """The Main Ledger ranges one assetVerify call reads."""

    contact_rows: list
    signature_rows: list
    voting_rows: list
    voting_rights_circulated: object


UNFORMATTED = "UNFORMATTED_VALUE"
"""Mirrors GAS ``Range.getValue()``: raw, not displayed, values."""


def _a1(tab: str, rng: str) -> str:
    return f"'{tab}'!{rng}"


def read_ledger() -> LedgerRows:
    """The four reads ``respondForSignature`` makes (E1 = voting_rights_circulated).

    Every read asks for UNFORMATTED_VALUE: GAS uses ``Range.getValue()``, which returns the raw
    value, while the Sheets API default hands back the cell's *displayed* text -- a 2dp format
    turned ``voting_rights`` 1040396.3553 into '1040396.36' and
    ``voting_rights_circulated`` 2502899.25215 into '2502899.25'.
    """
    contact = sheets.get_values(
        MAIN_LEDGER_ID, _a1(CONTACT_TAB, "A:R"), value_render_option=UNFORMATTED
    )
    signatures = sheets.get_values(
        MAIN_LEDGER_ID, _a1(SIGNATURES_TAB, "A:E"), value_render_option=UNFORMATTED
    )
    voting = sheets.get_values(
        MAIN_LEDGER_ID, _a1(VOTING_TAB, "A:H"), value_render_option=UNFORMATTED
    )
    e1 = sheets.get_values(MAIN_LEDGER_ID, _a1(LEDGER_TAB, "E1"), value_render_option=UNFORMATTED)
    circulated = e1[0][0] if e1 and e1[0] else ""
    return LedgerRows(contact, signatures, voting, circulated)


def write_signature_timestamp(row_number: int, stamp: str) -> None:
    """Stamp column C of the matched digital-signatures row (GAS getRange(i+1, 3))."""
    sheets.update_cell(MAIN_LEDGER_ID, _a1(SIGNATURES_TAB, f"{SIG_STAMP_COL}{row_number}"), stamp)


def timestamp_now() -> str:
    """GAS ``Utilities.formatDate(new Date(), ..., 'yyyyMMdd HH:mm:ss')``."""
    return datetime.now(SHEET_TZ).strftime("%Y%m%d %H:%M:%S")


def _cell(row: list, index: int):
    return row[index] if len(row) > index else None


def find_contributor(
    signature: str, contact_rows: list, signature_rows: list
) -> tuple[object, str | None, int | None]:
    """GAS ``findContributorBySignature``.

    Returns ``(contributor_name, error, matched_signature_row_number)``.  The row number is
    set whenever a DIGITAL SIGNATURES row matched -- ACTIVE or not -- because the Apps
    Script stamps column C in both cases.
    """
    for i in range(1, len(contact_rows)):  # row 0 is the header
        row = contact_rows[i]
        if _cell(row, CONTACT_SIGNATURE_COL) == signature:
            return _cell(row, CONTACT_NAME_COL), None, None
    for i in range(1, len(signature_rows)):
        row = signature_rows[i]
        if _cell(row, SIG_SIGNATURE_COL) == signature:
            name = _cell(row, SIG_NAME_COL)
            if _cell(row, SIG_STATUS_COL) == "ACTIVE":
                return name, None, i + 1
            return None, NOT_ACTIVE_ERROR, i + 1
    return None, NOT_FOUND_ERROR, None


def _to_number(value: object) -> float | None:
    """Coerce a Sheets-API cell to the JS number GAS gets from ``getValue()``.

    GAS reads these cells with ``SpreadsheetApp`` ``getValue()``, which returns a real JS
    number for a numeric cell. The Sheets **API** (what we have) hands back the cell's
    *formatted text* instead -- ``'12395.20102'`` -- so anything that assumes a number
    breaks. ``None`` is the "not a number at all" case; each caller decides whether that
    means a blank cell, a ``0``, or an error.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    if isinstance(value, str):
        value = value.strip().replace(",", "")
        if not value:
            return None
    try:
        return float(value)
    except ValueError:
        return None


def _to_fixed5(value: float) -> float:
    """JS ``parseFloat(x.toFixed(5))`` -- half-up, not Python's banker's rounding."""
    quantised = Decimal(str(value)).quantize(Decimal("0.00001"), rounding=ROUND_HALF_UP)
    return float(quantised)


def _voting_rights(voting_rows: list, contributor_name: object):
    for i in range(1, len(voting_rows)):  # row 0 is the header
        row = voting_rows[i]
        if _cell(row, VOTING_NAME_COL) == contributor_name:
            return _cell(row, VOTING_RIGHTS_COL)
    return _MISSING


def _is_zero(circulated: object) -> bool:
    """JS falsy-zero guard: ``circulated !== 0 ? total / circulated : 0``."""
    return circulated in (0, "", None)


def total_assets(holdings: Holdings) -> float:
    return holdings.off_chain_assets_usd + holdings.usdt_vault_usd + holdings.agl_investments_usd


def default_holdings() -> Holdings:
    """The four GAS value providers for ``?full=true`` (KAN-306).

    Delegates to :mod:`asset_verify_providers`; imported lazily because the providers module
    imports ``Holdings`` from here.  A provider that GAS lets throw (off-chain assets, USD
    provisions) is allowed to throw here too -- never an invented number.
    """
    from . import asset_verify_providers as providers

    return providers.load_holdings()


def respond_for_signature(
    signature: str | None, is_full: bool, holdings: Holdings | None = None
) -> dict:
    """GAS ``respondForSignature`` -- the same JSON body, same errors, same order."""
    if not signature:
        return {"error": MISSING_SIGNATURE_ERROR}
    rows = read_ledger()
    name, error, row_number = find_contributor(signature, rows.contact_rows, rows.signature_rows)
    if row_number is not None:
        write_signature_timestamp(row_number, timestamp_now())
    if error:
        return {"error": error}
    if not is_full:
        return {"contributor_name": name}
    voting = _voting_rights(rows.voting_rows, name)
    if voting is _MISSING:
        return {"error": NO_VOTING_ERROR}
    if holdings is None:
        holdings = default_holdings()
    total = total_assets(holdings)
    # GAS reads both of these with getValue(): a numeric cell arrives as a JS NUMBER and a
    # blank one as "". The Sheets API gives formatted TEXT, so coerce -- and fall back to the
    # raw cell when it is not numeric at all, which is exactly the shape GAS emits for blank.
    voting_out = _to_number(voting)
    if voting_out is None:
        voting_out = voting
    circulated_raw = rows.voting_rights_circulated
    circulated = _to_number(circulated_raw)
    circulated_out = circulated if circulated is not None else circulated_raw
    per_circulated = 0 if _is_zero(circulated) else total / circulated
    return {
        "contributor_name": name,
        "voting_rights": voting_out,
        "voting_rights_circulated": circulated_out,
        "total_assets": _to_fixed5(total),
        "asset_per_circulated_voting_right": _to_fixed5(per_circulated),
        "usd_provisions_for_cash_out": _to_fixed5(holdings.usd_provisions_for_cash_out),
    }
