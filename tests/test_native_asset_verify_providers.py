"""[KAN-306] the four ``?full=true`` providers -- parity with GAS ``web_app.js``.

Every expectation comes from
``google_app_scripts/1rLl94jQ9tDYdRvudnP0prPY5SEjvM07R4gPs6-vRyZEpSJhUqbiE3CZY/web_app.js``.
The sheets layer and the HTTP layer are both stubbed, so the tests pin the exact failure
behaviour GAS has: providers with no try/catch (off-chain assets, USD provisions) propagate,
the ones with a catch (USDT, Wix, resolveRedirect) return their GAS fallback value.
"""

from __future__ import annotations

import pytest

from truesight_dao_client.server.native import asset_verify_providers as pv
from truesight_dao_client.server.native.asset_verify import Holdings


def resp(status: int = 200, headers: dict | None = None, text: str = "{}"):
    return pv.HttpResponse(status=status, headers=headers or {}, text=text)


# --- getOffChainAssetValue: no try/catch in GAS -> propagates ---------------------------


def test_off_chain_asset_value_reads_d1(monkeypatch):
    monkeypatch.setattr(pv.sheets, "get_values", lambda sid, rng, key_path=None: [[1234.567891]])
    assert pv.get_off_chain_asset_value() == 1234.56789


def test_off_chain_asset_value_propagates_on_a_non_number(monkeypatch):
    """GAS does ``assets.toFixed(5)`` with no try/catch: a string throws."""
    monkeypatch.setattr(pv.sheets, "get_values", lambda sid, rng, key_path=None: [["oops"]])
    with pytest.raises(TypeError):
        pv.get_off_chain_asset_value()


def test_off_chain_asset_value_propagates_on_an_empty_cell(monkeypatch):
    monkeypatch.setattr(pv.sheets, "get_values", lambda sid, rng, key_path=None: [[]])
    with pytest.raises(TypeError):
        pv.get_off_chain_asset_value()


# --- the Sheets API hands back the *formatted string*, not a JS number ------------------
# GAS gets a real number from ``getValue()``; the API returns ``'12395.20102'``. Regression:
# the first dry-run 500'd with ``TypeError: off chain asset balance!D1 is not a number``.


def test_off_chain_asset_value_coerces_the_formatted_string(monkeypatch):
    monkeypatch.setattr(pv.sheets, "get_values", lambda sid, rng, key_path=None: [["12395.20102"]])
    assert pv.get_off_chain_asset_value() == 12395.20102


def test_off_chain_asset_value_coerces_a_thousands_separated_string(monkeypatch):
    monkeypatch.setattr(pv.sheets, "get_values", lambda sid, rng, key_path=None: [["12,395.20102"]])
    assert pv.get_off_chain_asset_value() == 12395.20102


@pytest.mark.parametrize(
    "value",
    [
        True,  # a bool is an int in python -- must NOT be read as 1
        ["nope"],  # not a scalar cell at all
        "  ",  # blank after stripping
        "N/A",  # the uncaught-TypeError case
        None,  # empty cell
    ],
)
def test_to_number_returns_none_for_a_non_numeric_cell(value):
    assert pv._to_number(value) is None


@pytest.mark.parametrize(("value", "expected"), [(7, 7.0), (1.5, 1.5), (" 8.25 ", 8.25)])
def test_to_number_passes_numbers_and_numeric_text_through(value, expected):
    assert pv._to_number(value) == expected


def test_off_chain_asset_value_propagates_a_sheets_failure(monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("sheets down")

    monkeypatch.setattr(pv.sheets, "get_values", boom)
    with pytest.raises(RuntimeError):
        pv.get_off_chain_asset_value()


# --- getUsdProvisionsForCashOut: no try/catch; 0 for a missing/unparseable row ----------


def test_provisions_finds_the_row_by_substring(monkeypatch):
    rows = [
        ["asset_type", "b", "c", "value_usd"],
        ["cash", 1, 1, 5],
        ["USD - provisions for voting rights cash out (2026)", 0, 0, 9876.543219],
    ]
    monkeypatch.setattr(pv.sheets, "get_values", lambda sid, rng, key_path=None: rows)
    assert pv.get_usd_provisions_for_cash_out() == 9876.54322


def test_provisions_coerces_a_formatted_string_value(monkeypatch):
    """Same API-formatted-text fix as off-chain assets: ``'9,876.543219'`` is a number."""
    rows = [["h"], [pv.PROVISIONS_LABEL, 0, 0, "9,876.543219"]]
    monkeypatch.setattr(pv.sheets, "get_values", lambda sid, rng, key_path=None: rows)
    assert pv.get_usd_provisions_for_cash_out() == 9876.54322


def test_provisions_parses_a_string_value(monkeypatch):
    rows = [["h"], ["", 0, 0, 0], [pv.PROVISIONS_LABEL, 0, 0, "12.5"]]
    monkeypatch.setattr(pv.sheets, "get_values", lambda sid, rng, key_path=None: rows)
    assert pv.get_usd_provisions_for_cash_out() == 12.5


def test_provisions_returns_zero_for_a_non_numeric_value(monkeypatch):
    rows = [["h"], [pv.PROVISIONS_LABEL, 0, 0, "n/a"]]
    monkeypatch.setattr(pv.sheets, "get_values", lambda sid, rng, key_path=None: rows)
    assert pv.get_usd_provisions_for_cash_out() == 0.0


def test_provisions_returns_zero_when_the_row_is_absent(monkeypatch):
    monkeypatch.setattr(pv.sheets, "get_values", lambda sid, rng, key_path=None: [["h"]])
    assert pv.get_usd_provisions_for_cash_out() == 0.0


# --- getUSDTBalanceInVault: catch-all -> 0 ----------------------------------------------


def test_usdt_balance_reads_ui_amount(monkeypatch):
    captured = {}

    def fake(url, *, method="GET", headers=None, body=None, follow_redirects=True):
        captured.update(url=url, method=method, body=body)
        return resp(text='{"result":{"value":{"uiAmount":250.123456}}}')

    monkeypatch.setattr(pv, "http_request", fake)
    monkeypatch.setenv("QUICKNODE_API_KEY", "qn-key")
    assert pv.get_usdt_balance_in_vault() == 250.12346
    assert captured["url"] == ("https://side-clean-replica.solana-mainnet.quiknode.pro/qn-key/")
    assert captured["method"] == "POST"
    assert "getTokenAccountBalance" in captured["body"]


def test_usdt_balance_returns_zero_on_any_error(monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("rpc down")

    monkeypatch.setenv("QUICKNODE_API_KEY", "qn-key")
    monkeypatch.setattr(pv, "http_request", boom)
    assert pv.get_usdt_balance_in_vault() == 0.0


def test_usdt_balance_returns_zero_on_a_malformed_payload(monkeypatch):
    monkeypatch.setenv("QUICKNODE_API_KEY", "qn-key")
    monkeypatch.setattr(pv, "http_request", lambda *_a, **_k: resp(text='{"error":1}'))
    assert pv.get_usdt_balance_in_vault() == 0.0


# --- getLedgerUrlsFromWix: catch-all -> [] ----------------------------------------------


def test_ledger_urls_filters_blanks_and_dedupes(monkeypatch):
    captured = {}

    def fake(url, *, method="GET", headers=None, body=None, follow_redirects=True):
        captured.update(url=url, headers=headers)
        return resp(
            text=(
                '{"dataItems":[{"data":{"contract_url":"u1"}}'
                ',{"data":{"contract_url":"u2"}}'
                ',{"data":{"contract_url":"u1"}}'
                ',{"data":{"contract_url":""}}'
                ',{"data":{}}]}'
            )
        )

    monkeypatch.setattr(pv, "http_request", fake)
    monkeypatch.setenv("WIX_API_KEY", "wix-key")
    assert pv.get_ledger_urls_from_wix() == ["u1", "u2"]
    assert captured["url"] == pv.WIX_QUERY_URL
    assert captured["headers"]["Authorization"] == "wix-key"
    assert captured["headers"]["wix-site-id"] == pv.WIX_SITE_ID


def test_ledger_urls_returns_empty_list_on_error(monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("wix down")

    monkeypatch.setenv("WIX_API_KEY", "wix-key")
    monkeypatch.setattr(pv, "http_request", boom)
    assert pv.get_ledger_urls_from_wix() == []


# --- redirect resolution ----------------------------------------------------------------


def test_sheet_resolved_url_hits_column_l_to_ab(monkeypatch):
    row = [""] * 28
    row[pv.SHIPMENT_URL_COL] = "https://docs.google.com/spreadsheets/d/AAA/edit"
    row[pv.SHIPMENT_RESOLVED_COL] = "https://docs.google.com/spreadsheets/d/AAA/edit"
    monkeypatch.setattr(pv.sheets, "get_values", lambda sid, rng, key_path=None: [row])
    assert pv._sheet_resolved_url("https://docs.google.com/spreadsheets/d/AAA/edit") == (
        "https://docs.google.com/spreadsheets/d/AAA/edit"
    )


def test_sheet_resolved_url_skips_a_row_without_a_resolution(monkeypatch):
    row = [""] * 28
    row[pv.SHIPMENT_URL_COL] = "u1"
    row[pv.SHIPMENT_RESOLVED_COL] = ""
    other = [""] * 28
    other[pv.SHIPMENT_URL_COL] = ""
    monkeypatch.setattr(pv.sheets, "get_values", lambda sid, rng, key_path=None: [row, other])
    assert pv._sheet_resolved_url("u1") == ""


def test_sheet_resolved_url_swallows_a_sheets_failure(monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("no access")

    monkeypatch.setattr(pv.sheets, "get_values", boom)
    assert pv._sheet_resolved_url("u1") == ""


@pytest.mark.parametrize(
    "content",
    [
        "window.location.href = 'https://x/y'",
        "window.location.replace('https://x/y')",
        '<meta http-equiv="refresh" content="0;url=https://x/y">',
    ],
)
def test_js_redirect_patterns(content):
    assert pv._js_redirect(content) == "https://x/y"


def test_js_redirect_without_a_match():
    assert pv._js_redirect("<html>nothing</html>") == ""


def test_absolute_resolves_a_relative_target():
    assert pv._absolute("/b", "https://h/a") == "https://h/b"


def test_absolute_returns_empty_when_resolution_fails(monkeypatch):
    def boom(*_a, **_k):
        raise ValueError("bad base")

    monkeypatch.setattr(pv.urllib.parse, "urljoin", boom)
    assert pv._absolute("/b", "not a url") == ""


def test_resolve_redirect_prefers_the_sheet(monkeypatch):
    monkeypatch.setattr(pv, "_sheet_resolved_url", lambda url: "https://resolved")
    assert pv.resolve_redirect("u1") == "https://resolved"


def test_resolve_redirect_returns_the_url_when_nothing_redirects(monkeypatch):
    monkeypatch.setattr(pv, "_sheet_resolved_url", lambda url: "")
    monkeypatch.setattr(pv, "http_request", lambda *_a, **_k: resp(text="<html>ok"))
    assert pv.resolve_redirect("https://docs.google.com/spreadsheets/d/AAA/edit") == (
        "https://docs.google.com/spreadsheets/d/AAA/edit"
    )


def test_resolve_redirect_follows_a_javascript_redirect(monkeypatch):
    monkeypatch.setattr(pv, "_sheet_resolved_url", lambda url: "")
    monkeypatch.setattr(
        pv, "http_request", lambda *_a, **_k: resp(text="window.location.href = 'https://x/y'")
    )
    assert pv.resolve_redirect("https://start") == "https://x/y"


def test_resolve_redirect_falls_back_to_the_current_url_on_a_bad_js_redirect(monkeypatch):
    monkeypatch.setattr(pv, "_sheet_resolved_url", lambda url: "")
    monkeypatch.setattr(pv, "_absolute", lambda target, base: "")
    monkeypatch.setattr(
        pv, "http_request", lambda *_a, **_k: resp(text="window.location.replace('/b')")
    )
    assert pv.resolve_redirect("https://start") == "https://start"


def test_resolve_redirect_follows_a_location_header(monkeypatch):
    monkeypatch.setattr(pv, "_sheet_resolved_url", lambda url: "")
    calls = []

    def fake(url, **_k):
        calls.append(url)
        if len(calls) == 1:
            return resp(status=302, headers={"Location": "https://second"})
        return resp(status=200, text="<html>done")

    monkeypatch.setattr(pv, "http_request", fake)
    assert pv.resolve_redirect("https://first") == "https://second"
    assert calls == ["https://first", "https://second"]


def test_resolve_redirect_uses_a_js_redirect_when_the_3xx_has_no_location(monkeypatch):
    monkeypatch.setattr(pv, "_sheet_resolved_url", lambda url: "")
    monkeypatch.setattr(
        pv,
        "http_request",
        lambda *_a, **_k: resp(
            status=302, text='<meta http-equiv="refresh" content="0;url=https://x/y">'
        ),
    )
    assert pv.resolve_redirect("https://start") == "https://x/y"


def test_resolve_redirect_returns_empty_when_a_3xx_has_no_location_and_no_js(
    monkeypatch,
):
    monkeypatch.setattr(pv, "_sheet_resolved_url", lambda url: "")
    monkeypatch.setattr(pv, "http_request", lambda *_a, **_k: resp(status=302, text=""))
    assert pv.resolve_redirect("https://start") == ""


def test_resolve_redirect_gives_up_after_the_redirect_budget(monkeypatch):
    monkeypatch.setattr(pv, "_sheet_resolved_url", lambda url: "")
    monkeypatch.setattr(
        pv,
        "http_request",
        lambda *_a, **_k: resp(status=301, headers={"Location": "https://loop"}),
    )
    assert pv.resolve_redirect("https://start") == ""


def test_resolve_redirect_swallows_an_http_failure(monkeypatch):
    monkeypatch.setattr(pv, "_sheet_resolved_url", lambda url: "")

    def boom(*_a, **_k):
        raise RuntimeError("network down")

    monkeypatch.setattr(pv, "http_request", boom)
    assert pv.resolve_redirect("https://start") == ""


# --- getTrueSightDAOEquityHoldings / getInvestmentHoldingsInAGL -------------------------


def test_spreadsheet_id_is_extracted_from_the_url():
    assert (
        pv._spreadsheet_id("https://docs.google.com/spreadsheets/d/1AbC-d_E/edit#gid=0")
        == "1AbC-d_E"
    )
    assert pv._spreadsheet_id("https://docs.google.com/spreadsheets/d/") == ""
    assert pv._spreadsheet_id("https://nope") == ""


def test_equity_holdings_sums_the_truesight_dao_usd_rows(monkeypatch):
    monkeypatch.setattr(pv, "resolve_redirect", lambda url: url)
    rows = [
        ["label", "amount", "currency"],
        ["TrueSight DAO", 100.5, "USD"],
        ["TrueSight DAO", 1, "EUR"],
        ["TrueSight DAO", "abc", "USD"],
        ["Other", 999, "USD"],
    ]
    monkeypatch.setattr(pv.sheets, "get_values", lambda sid, rng, key_path=None: rows)
    url = "https://docs.google.com/spreadsheets/d/AAA/edit"
    assert pv.get_true_sight_dao_equity_holdings([url]) == [100.5]


def test_equity_holdings_skips_an_unresolvable_url(monkeypatch):
    monkeypatch.setattr(pv, "resolve_redirect", lambda url: "")
    assert pv.get_true_sight_dao_equity_holdings(["u1"]) == []


def test_equity_holdings_skips_a_non_spreadsheet_url(monkeypatch):
    monkeypatch.setattr(pv, "resolve_redirect", lambda url: "https://example.com/x")
    assert pv.get_true_sight_dao_equity_holdings(["u1"]) == []


def test_equity_holdings_skips_a_ledger_it_cannot_open(monkeypatch):
    monkeypatch.setattr(pv, "resolve_redirect", lambda url: url)

    def boom(*_a, **_k):
        raise RuntimeError("no access")

    monkeypatch.setattr(pv.sheets, "get_values", boom)
    url = "https://docs.google.com/spreadsheets/d/AAA/edit"
    assert pv.get_true_sight_dao_equity_holdings([url]) == []


def test_investment_holdings_in_agl_sums_the_per_ledger_balances(monkeypatch):
    url = "https://docs.google.com/spreadsheets/d/AAA/edit"
    monkeypatch.setattr(pv, "get_ledger_urls_from_wix", lambda: [url])
    monkeypatch.setattr(pv, "resolve_redirect", lambda u: u)
    rows = [["h"], ["TrueSight DAO", 1.000005, "USD"], ["TrueSight DAO", 2, "USD"]]
    monkeypatch.setattr(pv.sheets, "get_values", lambda sid, rng, key_path=None: rows)
    assert pv.get_investment_holdings_in_agl() == 3.00001


# --- load_holdings ---------------------------------------------------------------------


def test_load_holdings_maps_the_four_providers(monkeypatch):
    monkeypatch.setattr(pv, "get_off_chain_asset_value", lambda: 1.0)
    monkeypatch.setattr(pv, "get_usdt_balance_in_vault", lambda: 2.0)
    monkeypatch.setattr(pv, "get_investment_holdings_in_agl", lambda: 3.0)
    monkeypatch.setattr(pv, "get_usd_provisions_for_cash_out", lambda: 4.0)
    assert pv.load_holdings() == Holdings(1.0, 2.0, 3.0, 4.0)


def test_load_holdings_lets_a_throwing_provider_propagate(monkeypatch):
    """Off-chain assets has no try/catch in GAS, so it must not be swallowed here."""

    def boom():
        raise RuntimeError("sheets down")

    monkeypatch.setattr(pv, "get_off_chain_asset_value", boom)
    with pytest.raises(RuntimeError):
        pv.load_holdings()


# --- http_request: the UrlFetchApp shim --------------------------------------------------


class _FakeResponse:
    status = 200
    headers = {"Content-Type": "text/plain"}

    def read(self):
        return b"hello"

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


def _fake_opener(seen):
    class FakeOpener:
        def open(self, request, timeout=None):  # noqa: D102
            seen["timeout"] = timeout
            seen["method"] = request.get_method()
            seen["data"] = request.data
            return _FakeResponse()

    def build_opener(*handlers):
        seen["handlers"] = handlers
        return FakeOpener()

    return build_opener


def test_http_request_posts_with_the_10s_timeout_and_no_redirect_handler(monkeypatch):
    seen = {}
    monkeypatch.setattr(pv.urllib.request, "build_opener", _fake_opener(seen))
    out = pv.http_request(
        "https://example.test/rpc",
        method="POST",
        headers={"Authorization": "k"},
        body="{}",
        follow_redirects=False,
    )
    assert (out.status, out.text) == (200, "hello")
    assert seen["timeout"] == pv.HTTP_TIMEOUT_SECONDS == 10
    assert seen["method"] == "POST"
    assert seen["data"] == b"{}"
    assert seen["handlers"] == (pv._NoRedirect,)


def test_http_request_uses_the_default_opener_when_redirects_are_followed(monkeypatch):
    seen = {}
    monkeypatch.setattr(pv.urllib.request, "build_opener", _fake_opener(seen))
    pv.http_request("https://example.test/x")
    assert seen["handlers"] == ()
    assert seen["method"] == "GET"
    assert seen["data"] is None


def test_no_redirect_handler_declines_to_chase(monkeypatch):
    """``followRedirects: false`` -- the 3xx is returned, not followed."""
    assert pv._NoRedirect().redirect_request(None, None, 302, "Found", {}, "https://x") is None


# --- unset Script Property: GAS falls back, so must we ---------------------------------


def test_usdt_balance_returns_zero_when_quicknode_key_is_unset(monkeypatch):
    monkeypatch.delenv("QUICKNODE_API_KEY", raising=False)
    calls = []
    monkeypatch.setattr(pv, "http_request", lambda *a, **k: calls.append(a) or resp(200, text="{}"))
    assert pv.get_usdt_balance_in_vault() == 0.0
    assert calls == [], "an unset key must not spend a doomed HTTP round-trip"


def test_wix_ledger_urls_empty_when_wix_key_is_unset(monkeypatch):
    monkeypatch.delenv("WIX_API_KEY", raising=False)
    calls = []
    monkeypatch.setattr(pv, "http_request", lambda *a, **k: calls.append(a) or resp(200, text="{}"))
    assert pv.get_ledger_urls_from_wix() == []
    assert calls == []


def test_holdings_with_both_keys_unset_matches_gas_fallback(monkeypatch):
    """off-chain + provisions are sheets-only (no key); USDT and AGL degrade to 0."""
    monkeypatch.delenv("QUICKNODE_API_KEY", raising=False)
    monkeypatch.delenv("WIX_API_KEY", raising=False)
    monkeypatch.setattr(
        pv.sheets,
        "get_values",
        lambda sid, rng, key_path=None: [[999.0]] if rng.endswith("!D1") else [[], ["x", 0, 0, 0]],
    )
    h = pv.load_holdings()
    assert h.usdt_vault_usd == 0.0
    assert h.agl_investments_usd == 0.0
    assert h.off_chain_assets_usd == 999.0
