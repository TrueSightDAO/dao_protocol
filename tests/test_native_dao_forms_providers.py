"""Tests for the external-ledger provider of the native daoForms port (KAN-306 R3b).

Every sheet read is faked; the assertions are on the shape ``dao_forms`` consumes, so
they pin the GAS contract (column offsets, url gating, per-ledger try/catch, the
``total_value`` null rule) rather than this module's internals.
"""

from __future__ import annotations

import importlib

import pytest

from truesight_dao_client.server.native import dao_forms
from truesight_dao_client.server.native import dao_forms_providers as providers

MAIN = dao_forms.MAIN_LEDGER_ID
LISTING = providers.SHIPMENT_LEDGER_LISTING_TAB
CURRENCIES = dao_forms.CURRENCIES_TAB
SHEET_URL = "https://docs.google.com/spreadsheets/d/LEDGER1/edit#gid=0"
OTHER_URL = "https://docs.google.com/spreadsheets/d/LEDGER2/edit#gid=0"
VIEW_URL = "https://truesight.me/ledger/agl15"
CONTRACT_URL = "https://truesight.me/contract/agl15"


class FakeSheets:
    """Stands in for ``sheets.get_values`` -- keyed by ``(spreadsheet_id, tab)``."""

    def __init__(self, rows=None, errors=None):
        self.rows = rows or {}
        self.errors = errors or {}
        self.calls = []

    def __call__(self, spreadsheet_id, a1_range, key_path=None, value_render_option=None):
        self.calls.append((spreadsheet_id, a1_range, value_render_option))
        tab = a1_range.split("!")[0].strip("'")
        key = (spreadsheet_id, tab)
        if key in self.errors:
            raise self.errors[key]
        return self.rows.get(key, [])


def install(monkeypatch, rows=None, errors=None):
    fake = FakeSheets(rows, errors)
    monkeypatch.setattr(providers.sheets, "get_values", fake)
    return fake


def listing_row(name, view="", contract="", resolved="", width=28):
    """One Shipment Ledger Listing row, padded out to the A..AB width the script reads."""
    row = [""] * width
    row[providers.NAME_OFFSET] = name
    row[providers.VIEW_URL_OFFSET] = view
    row[providers.CONTRACT_OFFSET] = contract
    row[providers.RESOLVED_OFFSET] = resolved
    return row


@pytest.mark.parametrize("letter,number", [("A", 1), ("H", 8), ("J", 10), ("AA", 27), ("AB", 28)])
def test_column_letter_and_number_round_trip(letter, number):
    assert providers.column_number(letter) == number
    assert providers.column_letter(number) == letter


def test_spreadsheet_id_is_pulled_out_of_a_sheets_url():
    assert providers.spreadsheet_id(SHEET_URL) == "LEDGER1"


@pytest.mark.parametrize(
    "url",
    ["", "https://truesight.me/ledger/agl15", "https://docs.google.com/document/d/x"],
)
def test_spreadsheet_id_is_blank_for_a_url_that_is_not_a_spreadsheet(url):
    assert providers.spreadsheet_id(url) == ""


def test_pad_restores_the_blank_cells_the_sheets_api_trims():
    assert providers.pad(["a"], 3) == ["a", "", ""]


def test_pad_leaves_a_full_row_alone():
    assert providers.pad(["a", "b", "c"], 3) == ["a", "b", "c"]


@pytest.mark.parametrize(
    "value,expected",
    [(3, 3), (3.0, 3), (2.5, 2.5), ("3", None), (None, None), (True, None)],
)
def test_as_number_needs_a_real_number_not_a_numeric_string(value, expected):
    assert providers._as_number(value) == expected


def test_resolve_unit_cost_prefers_the_prefixed_currency_name():
    costs = {"[AGL15] Bar": 10, "Bar": 1}
    assert providers.resolve_unit_cost(costs, "[AGL15] Bar", "Bar") == 10


def test_resolve_unit_cost_falls_back_to_the_bare_asset_name():
    assert providers.resolve_unit_cost({"Bar": 1}, "[AGL15] Bar", "Bar") == 1


def test_resolve_unit_cost_is_none_when_neither_matches():
    assert providers.resolve_unit_cost({}, "[AGL15] Bar", "Bar") is None


def test_resolve_unit_cost_ignores_a_blank_asset_name():
    assert providers.resolve_unit_cost({"": 5}, "[AGL15] ", None) is None


def test_shipment_rows_reads_the_listing_raw(monkeypatch):
    fake = install(monkeypatch, {(MAIN, LISTING): [listing_row("AGL15")]})
    providers.DaoFormsProviders().shipment_rows()
    assert fake.calls[0] == (MAIN, "'Shipment Ledger Listing'!A2:AB", "UNFORMATTED_VALUE")


def test_resolve_redirect_reads_the_resolved_url_from_the_matching_column_l_row(monkeypatch):
    rows = [listing_row("AGL15", contract=CONTRACT_URL, resolved=SHEET_URL)]
    install(monkeypatch, {(MAIN, LISTING): rows})
    assert providers.DaoFormsProviders().resolve_redirect(CONTRACT_URL) == SHEET_URL


def test_resolve_redirect_answers_blank_when_no_row_matches(monkeypatch):
    rows = [listing_row("AGL15", contract=CONTRACT_URL, resolved=SHEET_URL)]
    install(monkeypatch, {(MAIN, LISTING): rows})
    assert providers.DaoFormsProviders().resolve_redirect("https://truesight.me/nope") == ""


def test_resolve_redirect_answers_blank_for_an_empty_url(monkeypatch):
    install(monkeypatch, {})
    assert providers.DaoFormsProviders().resolve_redirect("   ") == ""


def test_resolve_redirect_skips_a_row_whose_column_ab_is_still_blank(monkeypatch):
    rows = [listing_row("AGL15", contract=CONTRACT_URL)]
    install(monkeypatch, {(MAIN, LISTING): rows})
    assert providers.DaoFormsProviders().resolve_redirect(CONTRACT_URL) == ""


def test_resolve_redirect_swallows_a_sheets_failure_like_the_script(monkeypatch):
    install(monkeypatch, errors={(MAIN, LISTING): RuntimeError("boom")})
    assert providers.DaoFormsProviders().resolve_redirect(CONTRACT_URL) == ""


def test_ledger_configs_carry_every_field_the_script_builds(monkeypatch):
    rows = [listing_row("AGL15", view=VIEW_URL, resolved=SHEET_URL)]
    install(monkeypatch, {(MAIN, LISTING): rows})
    assert providers.DaoFormsProviders().get_ledger_configs() == [
        {
            "ledger_name": "AGL15",
            "ledger_url": VIEW_URL,
            "ledger_spreadsheet_url": SHEET_URL,
            "sheet_name": "Balance",
            "manager_names_column": "H",
            "asset_name_column": "J",
            "asset_quantity_column": "I",
            "record_start_row": 6,
        }
    ]


def test_ledger_view_url_falls_back_to_the_spreadsheet_url(monkeypatch):
    install(monkeypatch, {(MAIN, LISTING): [listing_row("AGL15", resolved=SHEET_URL)]})
    config = providers.DaoFormsProviders().get_ledger_configs()[0]
    assert config["ledger_url"] == SHEET_URL


def test_ledger_configs_skip_blank_and_placeholder_names(monkeypatch):
    rows = [
        listing_row(""),
        listing_row("0", resolved=SHEET_URL),
        listing_row("AGL15", resolved=SHEET_URL),
    ]
    install(monkeypatch, {(MAIN, LISTING): rows})
    names = [c["ledger_name"] for c in providers.DaoFormsProviders().get_ledger_configs()]
    assert names == ["AGL15"]


def test_ledger_configs_skip_a_row_with_no_resolved_url_at_all(monkeypatch):
    install(monkeypatch, {(MAIN, LISTING): [listing_row("AGL15")]})
    assert providers.DaoFormsProviders().get_ledger_configs() == []


def test_ledger_configs_resolve_a_blank_column_ab_through_column_l(monkeypatch):
    rows = [
        listing_row("AGL15", contract=CONTRACT_URL),
        listing_row("AGL15", contract=CONTRACT_URL, resolved=SHEET_URL),
    ]
    install(monkeypatch, {(MAIN, LISTING): rows})
    configs = providers.DaoFormsProviders().get_ledger_configs()
    assert [c["ledger_spreadsheet_url"] for c in configs] == [SHEET_URL, SHEET_URL]


def test_ledger_configs_skip_a_url_that_is_not_a_google_sheet(monkeypatch):
    rows = [listing_row("AGL15", resolved="https://truesight.me/ledger/agl15")]
    install(monkeypatch, {(MAIN, LISTING): rows})
    assert providers.DaoFormsProviders().get_ledger_configs() == []


def test_ledger_configs_degrade_to_empty_when_the_listing_read_fails(monkeypatch):
    install(monkeypatch, errors={(MAIN, LISTING): RuntimeError("boom")})
    assert providers.DaoFormsProviders().get_ledger_configs() == []


def test_balance_rows_read_the_three_columns_as_one_bounding_range(monkeypatch):
    fake = install(monkeypatch, {("LEDGER1", "Balance"): [["Gary Teh", 12, "Bar"]]})
    triples = providers.DaoFormsProviders().balance_rows({"ledger_spreadsheet_url": SHEET_URL})
    assert fake.calls[0] == ("LEDGER1", "'Balance'!H6:J", "UNFORMATTED_VALUE")
    assert triples == [("Gary Teh", "Bar", 12)]


def test_balance_rows_pad_a_ragged_row_instead_of_leaking_none(monkeypatch):
    install(monkeypatch, {("LEDGER1", "Balance"): [["Gary Teh"], []]})
    triples = providers.DaoFormsProviders().balance_rows({"ledger_spreadsheet_url": SHEET_URL})
    assert triples == [("Gary Teh", "", ""), ("", "", "")]


def test_balance_rows_use_the_configured_columns(monkeypatch):
    fake = install(monkeypatch, {("LEDGER1", "Balance"): [["Bar", "Gary Teh", 3]]})
    config = {
        "ledger_spreadsheet_url": SHEET_URL,
        "manager_names_column": "B",
        "asset_name_column": "A",
        "asset_quantity_column": "C",
        "sheet_name": "Balance",
        "record_start_row": 4,
    }
    triples = providers.DaoFormsProviders().balance_rows(config)
    assert fake.calls[0][1] == "'Balance'!A4:C"
    assert triples == [("Gary Teh", "Bar", 3)]


def test_balance_rows_fall_back_to_the_ledger_view_url_for_the_id(monkeypatch):
    install(monkeypatch, {("LEDGER1", "Balance"): [["Gary Teh", 1, "Bar"]]})
    config = {"ledger_url": SHEET_URL}
    assert providers.DaoFormsProviders().balance_rows(config) == [("Gary Teh", "Bar", 1)]


def test_balance_rows_of_a_non_spreadsheet_url_are_empty(monkeypatch):
    fake = install(monkeypatch, {("LEDGER1", "Balance"): [["Gary Teh", 1, "Bar"]]})
    config = {"ledger_spreadsheet_url": "https://truesight.me/ledger/agl15"}
    assert providers.DaoFormsProviders().balance_rows(config) == []
    assert fake.calls == []


def test_managers_from_ledgers_dedupe_across_ledgers(monkeypatch):
    rows = [
        listing_row("AGL15", resolved=SHEET_URL),
        listing_row("AGL16", resolved=OTHER_URL),
    ]
    install(
        monkeypatch,
        {
            (MAIN, LISTING): rows,
            ("LEDGER1", "Balance"): [["Gary Teh", 1, "Bar"], ["", 2, "Baz"]],
            ("LEDGER2", "Balance"): [["Gary Teh", 3, "Qux"], ["Kirsten", 4, "Quux"]],
        },
    )
    assert providers.DaoFormsProviders().get_managers_from_ledgers() == [
        "Gary Teh",
        "Kirsten",
    ]


def test_managers_from_ledgers_skip_a_ledger_that_fails_to_read(monkeypatch):
    rows = [
        listing_row("AGL15", resolved=SHEET_URL),
        listing_row("AGL16", resolved=OTHER_URL),
    ]
    install(
        monkeypatch,
        rows={(MAIN, LISTING): rows, ("LEDGER2", "Balance"): [["Kirsten", 4, "Quux"]]},
        errors={("LEDGER1", "Balance"): RuntimeError("boom")},
    )
    assert providers.DaoFormsProviders().get_managers_from_ledgers() == ["Kirsten"]


def test_ledger_asset_rows_are_the_asset_and_quantity_pairs(monkeypatch):
    rows = [listing_row("AGL15", resolved=SHEET_URL)]
    install(
        monkeypatch,
        {(MAIN, LISTING): rows, ("LEDGER1", "Balance"): [["Gary Teh", 2, "Bar"]]},
    )
    config = providers.DaoFormsProviders().get_ledger_configs()[0]
    assert providers.DaoFormsProviders().get_ledger_asset_rows(config) == [("Bar", 2)]


def test_currencies_unit_cost_map_skips_blank_names_costs_and_non_numbers(monkeypatch):
    rows = [
        [None, 5],
        ["", 6],
        ["Bar"],
        ["Baz", ""],
        ["Qux", "n/a"],
        ["Quux", 4],
        ["Corge", 2.5],
    ]
    install(monkeypatch, {(MAIN, CURRENCIES): rows})
    assert providers.DaoFormsProviders().currencies_unit_cost_map() == {
        "Quux": 4,
        "Corge": 2.5,
    }


def test_augment_with_ledgers_prices_the_managers_holdings_from_currencies(monkeypatch):
    rows = [listing_row("AGL15", resolved=SHEET_URL)]
    install(
        monkeypatch,
        rows={
            (MAIN, LISTING): rows,
            ("LEDGER1", "Balance"): [
                ["Gary Teh", 2, "Bar"],
                ["Kirsten", 5, "Bar"],
                ["Gary Teh", 1, "Bare Only"],
            ],
            (MAIN, CURRENCIES): [["[AGL15] Bar", 10], ["Bare Only", 4]],
        },
    )
    result: list = []
    providers.DaoFormsProviders().augment_with_ledgers("Gary Teh", result)
    assert result == [
        {"currency": "[AGL15] Bar", "amount": 2, "unit_cost": 10, "total_value": 20},
        {"currency": "[AGL15] Bare Only", "amount": 1, "unit_cost": 4, "total_value": 4},
    ]


def test_augment_with_ledgers_leaves_total_value_null_without_a_unit_cost(monkeypatch):
    rows = [listing_row("AGL15", resolved=SHEET_URL)]
    install(
        monkeypatch,
        rows={
            (MAIN, LISTING): rows,
            ("LEDGER1", "Balance"): [["Gary Teh", 2, "Bar"]],
            (MAIN, CURRENCIES): [],
        },
    )
    result: list = []
    providers.DaoFormsProviders().augment_with_ledgers("Gary Teh", result)
    assert result == [
        {"currency": "[AGL15] Bar", "amount": 2, "unit_cost": None, "total_value": None}
    ]


def test_augment_with_ledgers_needs_a_numeric_quantity_for_total_value(monkeypatch):
    rows = [listing_row("AGL15", resolved=SHEET_URL)]
    install(
        monkeypatch,
        rows={
            (MAIN, LISTING): rows,
            ("LEDGER1", "Balance"): [["Gary Teh", "2", "Bar"]],
            (MAIN, CURRENCIES): [["[AGL15] Bar", 10]],
        },
    )
    result: list = []
    providers.DaoFormsProviders().augment_with_ledgers("Gary Teh", result)
    assert result == [
        {"currency": "[AGL15] Bar", "amount": "2", "unit_cost": 10, "total_value": None}
    ]


def test_augment_with_ledgers_skips_a_ledger_that_fails_to_read(monkeypatch):
    rows = [
        listing_row("AGL15", resolved=SHEET_URL),
        listing_row("AGL16", resolved=OTHER_URL),
    ]
    install(
        monkeypatch,
        rows={
            (MAIN, LISTING): rows,
            ("LEDGER2", "Balance"): [["Gary Teh", 1, "Qux"]],
            (MAIN, CURRENCIES): [["[AGL16] Qux", 3]],
        },
        errors={("LEDGER1", "Balance"): RuntimeError("boom")},
    )
    result: list = []
    providers.DaoFormsProviders().augment_with_ledgers("Gary Teh", result)
    assert result == [{"currency": "[AGL16] Qux", "amount": 1, "unit_cost": 3, "total_value": 3}]


def test_the_route_installs_the_real_provider():
    from truesight_dao_client.server.routes import dao_forms as route

    importlib.reload(route)
    assert isinstance(dao_forms._providers, providers.DaoFormsProviders)


# --- B1: a ledger without a Balance tab is skipped and logged, like GAS ------------------


def _single_ledger_configs(monkeypatch, errors=None):
    install(
        monkeypatch,
        rows={(MAIN, LISTING): [listing_row("AGL1", resolved=SHEET_URL)]},
        errors=errors,
    )
    configs = providers.DaoFormsProviders().get_ledger_configs()
    assert [config["ledger_name"] for config in configs] == ["AGL1"]
    return configs


def test_get_ledger_asset_rows_reads_the_pairs_when_the_balance_tab_exists(monkeypatch):
    configs = _single_ledger_configs(monkeypatch, errors=None)
    install(
        monkeypatch,
        rows={
            (MAIN, LISTING): [listing_row("AGL1", resolved=SHEET_URL)],
            ("LEDGER1", "Balance"): [["Alice", 4, "Bar A"]],
        },
    )
    assert providers.DaoFormsProviders().get_ledger_asset_rows(configs[0]) == [("Bar A", 4)]


def test_get_ledger_asset_rows_skips_and_logs_a_ledger_with_no_balance_tab(monkeypatch, caplog):
    """AGL1 / AGL3 / MAIN have no ``Balance`` tab: the API answers HTTP 400, GAS skips it."""
    configs = _single_ledger_configs(monkeypatch)
    install(
        monkeypatch,
        rows={(MAIN, LISTING): [listing_row("AGL1", resolved=SHEET_URL)]},
        errors={("LEDGER1", "Balance"): RuntimeError("HttpError 400: Unable to parse range")},
    )
    with caplog.at_level("WARNING"):
        assert providers.DaoFormsProviders().get_ledger_asset_rows(configs[0]) == []
    assert "skipping ledger AGL1" in caplog.text
    assert "Unable to parse range" in caplog.text


def test_all_currencies_survives_a_ledger_that_cannot_be_read(monkeypatch):
    """The B1 regression: one unreadable ledger used to lose the whole ?all_currencies."""
    _single_ledger_configs(monkeypatch)
    install(
        monkeypatch,
        rows={
            (MAIN, LISTING): [listing_row("AGL1", resolved=SHEET_URL)],
            (MAIN, dao_forms.INVENTORY_TAB): [["", "", "", "", ""], ["Bar A", "Alice", 2, 10, 20]],
        },
        errors={("LEDGER1", "Balance"): RuntimeError("HttpError 400: Unable to parse range")},
    )
    previous = dao_forms.set_providers(providers.DaoFormsProviders())
    try:
        body = dao_forms.list_all_currencies()
    finally:
        dao_forms.set_providers(previous)
    assert body["status"] == "success"
    assert body["data"]["currencies"][0]["product_name"] == "Bar A"
    assert body["data"]["currencies"][0]["total_quantity"] == 2
