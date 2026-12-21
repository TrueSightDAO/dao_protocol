#!/usr/bin/env python3
"""The four ``?full=true`` value providers for native assetVerify (KAN-306).

Ported from the same Apps Script as the rest of the endpoint --
``google_app_scripts/1rLl94jQ9tDYdRvudnP0prPY5SEjvM07R4gPs6-vRyZEpSJhUqbiE3CZY/web_app.js``:

===========================  ===========================================================
GAS function                 what it reads
===========================  ===========================================================
``getOffChainAssetValue``    Main Ledger ``off chain asset balance!D1``
``getUSDTBalanceInVault``    QuickNode Solana JSON-RPC ``getTokenAccountBalance`` (USDT)
``getInvestmentHoldingsInAGL``  Wix ``AgroverseShipments`` -> ``contract_url`` list, then
                             each ledger's ``Balance`` tab (row A=``TrueSight DAO``, C=``USD``)
``getUsdProvisionsForCashOut``  ``off chain asset balance`` row
                             ``USD - provisions for voting rights cash out`` -> column D
===========================  ===========================================================

**Failure behaviour is mirrored exactly**, including the asymmetry:

* ``getOffChainAssetValue`` and ``getUsdProvisionsForCashOut`` have NO try/catch in GAS, so a
  sheets failure propagates out of ``respondForSignature`` (Edgar turns it into a 500, GAS
  into its HTML exception page -- neither invents a zero).
* ``getUSDTBalanceInVault`` catches everything and returns ``0``; so do we.
* ``getLedgerUrlsFromWix`` catches everything and returns ``[]`` (so AGL holdings become 0).
* each ledger in ``getTrueSightDAOEquityHoldings`` is individually try/caught and skipped.
* ``resolveRedirect`` catches everything and returns ``''``.

No caching: GAS re-reads all four on every call, so this module does too.

**Secrets -- nothing is committed.** GAS reads both of these from Script Properties via
``Credentials.js`` ``getCredentials()`` (``props.getProperty(...)``).  The env var names below
are IDENTICAL to the Script Property names, so provisioning is a straight copy:

* ``QUICKNODE_API_KEY`` -- Solana RPC key, interpolated into
  ``https://side-clean-replica.solana-mainnet.quiknode.pro/<key>/``
* ``WIX_API_KEY`` -- sent as the ``Authorization`` header on the Wix data query

Non-secret constants (account id, site id, vault wallet address) are inlined below.
"""

from __future__ import annotations

import json
import os
import re
import urllib.parse
import urllib.request
from dataclasses import dataclass

from ..sheets import base as sheets
from .asset_verify import MAIN_LEDGER_ID, Holdings, _cell, _to_fixed5

REQUIRED_ENV_VARS = ("QUICKNODE_API_KEY", "WIX_API_KEY")

ASSET_SHEET_TAB = "off chain asset balance"
SHIPMENT_TAB = "Shipment Ledger Listing"
BALANCE_TAB = "Balance"

SHIPMENT_URL_COL = 11  # column L
SHIPMENT_RESOLVED_COL = 27  # column AB
BALANCE_LABEL_COL = 0  # column A
BALANCE_AMOUNT_COL = 1  # column B
BALANCE_CURRENCY_COL = 2  # column C
PROVISIONS_LABEL_COL = 0  # column A
PROVISIONS_VALUE_COL = 3  # column D

PROVISIONS_LABEL = "USD - provisions for voting rights cash out"

WIX_QUERY_URL = (
    "https://www.wixapis.com/wix-data/v2/items/query?dataCollectionId=AgroverseShipments"
)
WIX_ACCOUNT_ID = "0e2cde5f-b353-468b-9f4e-36835fc60a0e"
WIX_SITE_ID = "d45a189f-d0cc-48de-95ee-30635a95385f"

SOLANA_VAULT_ADDRESS = "BkcbCEnD14C7cYiN6VwpYuGmpVrjfoRwobhQQScBugqQ"
QUICKNODE_RPC_TEMPLATE = "https://side-clean-replica.solana-mainnet.quiknode.pro/{key}/"

HTTP_TIMEOUT_SECONDS = 10
MAX_REDIRECTS = 10

_SPREADSHEET_HOST = "docs.google.com/spreadsheets"
_SPREADSHEET_ID_RE = re.compile(r"/spreadsheets/d/([A-Za-z0-9_-]+)")
_JS_REDIRECT_PATTERNS = (
    re.compile(r"window\.location\.(?:replace|href)\s*=\s*['\"]([^'\"]+)['\"]", re.I),
    re.compile(r"window\.location\.replace\(['\"]([^'\"]+)['\"]\)", re.I),
    re.compile(
        r"<meta\s+http-equiv=['\"]refresh['\"]\s*content=['\"]\d+;url=([^'\"]+)['\"]",
        re.I,
    ),
)


@dataclass(frozen=True)
class HttpResponse:
    """The sliver of ``UrlFetchApp.fetch``'s response the port needs."""

    status: int
    headers: dict
    text: str


def _a1(tab: str, rng: str) -> str:
    return f"'{tab}'!{rng}"


def _env(name: str) -> str:
    return os.environ.get(name, "")


def _missing_key(name: str) -> bool:
    """True when a GAS Script Property that this provider needs is absent.

    In GAS an unset property evaluates to ``undefined``, so the outbound call still fires
    with the literal string ``undefined`` in the URL / ``Authorization`` header, fails, and
    the surrounding ``try/catch`` swallows it -- the observable result is therefore ``0``
    (USDT balance) or ``[]`` (Wix ledger URLs), never an exception.  We short-circuit to
    that exact value rather than spend an HTTP round-trip on a request that cannot
    authenticate.
    """
    return not _env(name)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """``followRedirects: false`` -- surface the 3xx instead of chasing it."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


def http_request(
    url: str,
    *,
    method: str = "GET",
    headers: dict | None = None,
    body: str | None = None,
    follow_redirects: bool = True,
) -> HttpResponse:
    """``UrlFetchApp.fetch`` with the port's 10s per-request timeout."""
    request = urllib.request.Request(  # noqa: S310 - URLs are all hardcoded https
        url, data=body.encode() if body is not None else None, method=method
    )
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    opener = (
        urllib.request.build_opener()
        if follow_redirects
        else urllib.request.build_opener(_NoRedirect)
    )
    with opener.open(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
        return HttpResponse(
            status=response.status,
            headers=dict(response.headers),
            text=response.read().decode("utf-8", "replace"),
        )


# --- provider 1: off chain asset balance!D1 ----------------------------------------------


def _to_number(value: object) -> float | None:
    """Coerce a Sheets-API cell to the JS number GAS would have got from ``getValue()``.

    GAS reads these cells with ``SpreadsheetApp`` ``getValue()``, which returns a real JS
    number for a numeric cell. The Sheets **API** (what we have) instead hands back the
    cell's *formatted text* -- ``'12395.20102'`` -- so a bare ``isinstance(x, float)``
    check raises on every call. ``None`` is the ``isNaN`` case; each caller handles it
    the way its GAS branch does.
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


def get_off_chain_asset_value() -> float:
    rows = sheets.get_values(MAIN_LEDGER_ID, _a1(ASSET_SHEET_TAB, "D1"))
    value = rows[0][0] if rows and rows[0] else None
    number = _to_number(value)
    if number is None:
        # GAS: ``assets.toFixed(5)`` on a non-number throws TypeError, uncaught.
        raise TypeError("off chain asset balance!D1 is not a number")
    return _to_fixed5(number)


# --- provider 4: USD provisions for voting-rights cash-out -------------------------------


def get_usd_provisions_for_cash_out() -> float:
    rows = sheets.get_values(MAIN_LEDGER_ID, _a1(ASSET_SHEET_TAB, "A:Z"))
    for row in rows[1:]:  # row 0 is the header
        label = _cell(row, PROVISIONS_LABEL_COL)
        label = str(label).strip() if label else ""
        if PROVISIONS_LABEL in label:
            number = _to_number(_cell(row, PROVISIONS_VALUE_COL))
            if number is None:
                return 0.0  # GAS: ``isNaN(num) ? 0``
            return _to_fixed5(number)
    return 0.0  # GAS: row not found -> 0


# --- provider 2: USDT balance in the Solana vault ----------------------------------------


def get_usdt_balance_in_vault() -> float:
    if _missing_key("QUICKNODE_API_KEY"):
        return 0.0  # GAS: unset Script Property -> UrlFetchApp throws -> catch -> 0
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "getTokenAccountBalance",
            "params": [SOLANA_VAULT_ADDRESS],
        }
    )
    try:
        response = http_request(
            QUICKNODE_RPC_TEMPLATE.format(key=_env("QUICKNODE_API_KEY")),
            method="POST",
            headers={"Content-Type": "application/json"},
            body=body,
        )
        payload = json.loads(response.text)
        return _to_fixed5(float(payload["result"]["value"]["uiAmount"]))
    except Exception:  # noqa: BLE001 - GAS swallows and returns 0
        return 0.0


# --- redirect resolution (needed by provider 3) ------------------------------------------


def _sheet_resolved_url(url: str) -> str:
    """``Shipment Ledger Listing``: column L -> column AB, else ''."""
    try:
        rows = sheets.get_values(MAIN_LEDGER_ID, _a1(SHIPMENT_TAB, "A2:AB"))
    except Exception:  # noqa: BLE001 - GAS logs and falls through to HTTP
        return ""
    for row in rows:
        ledger_url = (
            str(_cell(row, SHIPMENT_URL_COL)).strip() if _cell(row, SHIPMENT_URL_COL) else ""
        )
        if ledger_url and ledger_url in (url, url.strip()):
            resolved = _cell(row, SHIPMENT_RESOLVED_COL)
            if resolved:
                return str(resolved).strip()
    return ""


def _js_redirect(content: str) -> str:
    for pattern in _JS_REDIRECT_PATTERNS:
        match = pattern.search(content)
        if match:
            return match.group(1)
    return ""


def _absolute(target: str, base: str) -> str:
    """GAS ``new URL(target, new URL(base))``; '' if it cannot be resolved."""
    try:
        return urllib.parse.urljoin(base, target)
    except ValueError:
        return ""


def resolve_redirect(url: str) -> str:
    resolved = _sheet_resolved_url(url)
    if resolved:
        return resolved
    try:
        current = url
        for _ in range(MAX_REDIRECTS):
            response = http_request(current, follow_redirects=False)
            if response.status < 300 or response.status >= 400:
                js = _js_redirect(response.text)
                if js:
                    return _absolute(js, current) or current
                return current
            location = response.headers.get("Location") or response.headers.get("location")
            if not location:
                js = _js_redirect(response.text)
                return _absolute(js, current) if js else ""
            current = location
        return ""
    except Exception:  # noqa: BLE001 - GAS catches and returns ''
        return ""


# --- provider 3: AGL investment holdings -------------------------------------------------


def get_ledger_urls_from_wix() -> list:
    if _missing_key("WIX_API_KEY"):
        return []  # GAS: unset Script Property -> 401 -> catch -> []
    headers = {
        "Content-Type": "application/json",
        "Authorization": _env("WIX_API_KEY"),
        "wix-account-id": WIX_ACCOUNT_ID,
        "wix-site-id": WIX_SITE_ID,
    }
    try:
        response = http_request(WIX_QUERY_URL, method="POST", headers=headers, body=json.dumps({}))
        payload = json.loads(response.text)
        urls = []
        for item in payload["dataItems"]:
            url = (item.get("data") or {}).get("contract_url")
            if url and url not in urls:
                urls.append(url)
        return urls
    except Exception:  # noqa: BLE001 - GAS catches and returns []
        return []


def _spreadsheet_id(url: str) -> str:
    match = _SPREADSHEET_ID_RE.search(url)
    return match.group(1) if match else ""


def get_true_sight_dao_equity_holdings(ledger_urls: list) -> list:
    balances = []
    for url in ledger_urls:
        resolved = resolve_redirect(url)
        if not resolved or _SPREADSHEET_HOST not in resolved:
            continue
        spreadsheet_id = _spreadsheet_id(resolved)
        try:
            rows = sheets.get_values(spreadsheet_id, _a1(BALANCE_TAB, "A:Z"))
        except Exception:  # noqa: BLE001 - GAS skips the ledger
            continue
        for row in rows:
            if (
                _cell(row, BALANCE_LABEL_COL) == "TrueSight DAO"
                and _cell(row, BALANCE_CURRENCY_COL) == "USD"
            ):
                balance = _cell(row, BALANCE_AMOUNT_COL)
                if isinstance(balance, (int, float)) and not isinstance(balance, bool):
                    balances.append(_to_fixed5(float(balance)))
    return balances


def get_investment_holdings_in_agl() -> float:
    holdings = get_true_sight_dao_equity_holdings(get_ledger_urls_from_wix())
    return _to_fixed5(sum(holdings))


def load_holdings() -> Holdings:
    """The four providers, evaluated in GAS's own order."""
    off_chain = get_off_chain_asset_value()
    usdt = get_usdt_balance_in_vault()
    agl = get_investment_holdings_in_agl()
    provisions = get_usd_provisions_for_cash_out()
    return Holdings(
        off_chain_assets_usd=off_chain,
        usdt_vault_usd=usdt,
        agl_investments_usd=agl,
        usd_provisions_for_cash_out=provisions,
    )
