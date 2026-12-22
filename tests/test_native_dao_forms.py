"""Tests for the native ``daoForms`` port (KAN-306 R3).

Mirrors ``web_app.js`` -> ``doGet``. Pure logic over fake sheets; the external-ledger
provider is the seam a later unit fills in.
"""

from __future__ import annotations

import pytest

from truesight_dao_client.server.native import dao_forms

INVENTORY_TAB = dao_forms.INVENTORY_TAB
CONTACT_TAB = dao_forms.CONTACT_TAB
CURRENCIES_TAB = dao_forms.CURRENCIES_TAB


class FakeLedger:
    """Stands in for ``sheets.get_values`` -- keyed by the quoted tab in the A1 range."""

    def __init__(self, rows=None, error=None):
        self.rows = rows or {}
        self.error = error
        self.calls = []

    def __call__(self, spreadsheet_id, a1_range, key_path=None, value_render_option=None):
        self.calls.append((spreadsheet_id, a1_range, value_render_option))
        if self.error is not None:
            raise self.error
        for tab, rows in self.rows.items():
            if f"'{tab}'!" in a1_range:
                return rows
        return []


class FakeProviders:
    """The external-ledger seam (KAN-306 R3b supplies the real one)."""

    def __init__(self, configs=None, managers=None, asset_rows=None, extra=None):
        self.configs = configs or []
        self.managers = managers or []
        self.asset_rows = asset_rows or []
        self.extra = extra
        self.augmented = []

    def get_ledger_configs(self):
        return self.configs

    def get_managers_from_ledgers(self):
        return self.managers

    def get_ledger_asset_rows(self, config):
        return self.asset_rows

    def augment_with_ledgers(self, manager_name, result):
        self.augmented.append(manager_name)
        if self.extra is not None:
            result.append(self.extra)


@pytest.fixture(autouse=True)
def _clean_providers():
    previous = dao_forms.set_providers(dao_forms.NullProviders())
    yield
    dao_forms.set_providers(previous)


def install(monkeypatch, **kwargs):
    ledger = FakeLedger(**kwargs)
    monkeypatch.setattr(dao_forms.sheets, "get_values", ledger)
    return ledger


def currency_row(name, weight):
    row = [name] + [""] * 9 + [weight]
    return row


# --------------------------------------------------------------------------- helpers


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, ""),
        ("", ""),
        (False, ""),
        (0, ""),
        (0.0, ""),
        (True, "true"),
        ("Minted", "Minted"),
        (7, "7"),
    ],
)
def test_s_mirrors_gas_falsy_collapse(value, expected):
    assert dao_forms._s(value) == expected


def test_cell_survives_a_ragged_row():
    assert dao_forms._cell([], 0) == ""
    assert dao_forms._cell(["a"], 7) == ""
    assert dao_forms._cell(["a"], -1) == ""
    assert dao_forms._cell(["a"], 0) == "a"


def test_raw_survives_a_ragged_row_and_stays_unformatted():
    assert dao_forms._raw([], 0) is None
    assert dao_forms._raw([1], 5) is None
    assert dao_forms._raw([1], -1) is None
    assert dao_forms._raw([5.5], 0) == 5.5


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, None),
        ("", None),
        (True, None),
        (0, 0.0),
        (12, 12.0),
        (2.5, 2.5),
        ("44.84", 44.84),
        ("12 apples", 12.0),
        ("abc", None),
        ("-3", -3.0),
    ],
)
def test_parse_float_matches_js_parse_float(raw, expected):
    assert dao_forms._parse_float(raw) == expected


def test_flag_treats_any_non_empty_value_as_true():
    """NOT the R2 ``=== 'true'`` style: ``?list=0`` and ``?list=false`` both list."""
    assert dao_forms._flag({"list": "1"}, "list") is True
    assert dao_forms._flag({"list": "0"}, "list") is True
    assert dao_forms._flag({"list": "false"}, "list") is True
    assert dao_forms._flag({"list": ""}, "list") is False
    assert dao_forms._flag({}, "list") is False


def test_encode_matches_encode_uri_component():
    assert dao_forms._encode("Gary Teh") == "Gary%20Teh"
    assert dao_forms._encode("a!*'()~-_.b") == "a!*'()~-_.b"
    assert dao_forms._encode("A&B") == "A%26B"


def test_error_message_falls_back_to_the_exception_type():
    assert dao_forms._error_message(RuntimeError(" boom ")) == "boom"
    assert dao_forms._error_message(ValueError()) == "ValueError"


def test_null_providers_answer_empty():
    providers = dao_forms.NullProviders()
    assert providers.get_ledger_configs() == []
    assert providers.get_managers_from_ledgers() == []
    assert providers.get_ledger_asset_rows({"ledger_name": "AGL1"}) == []
    assert providers.augment_with_ledgers("Gary Teh", []) is None


def test_set_providers_returns_the_previous_provider():
    replacement = FakeProviders()
    previous = dao_forms.set_providers(replacement)
    assert dao_forms._providers is replacement
    assert isinstance(previous, dao_forms.NullProviders)


# ------------------------------------------------------------------------- recipients


def test_recipients_dedupes_and_drops_blanks(monkeypatch):
    install(monkeypatch, rows={CONTACT_TAB: [["Gary Teh"], [""], ["Gary Teh"], ["Kirsten"]]})
    assert dao_forms.list_recipients() == [
        {"key": "Gary%20Teh", "name": "Gary Teh"},
        {"key": "Kirsten", "name": "Kirsten"},
    ]


def test_recipients_of_a_missing_tab_is_empty(monkeypatch):
    install(monkeypatch, rows={})
    assert dao_forms.list_recipients() == []


# ----------------------------------------------------------------------------- list


def test_list_managers_reads_the_main_ledger_then_the_external_ones(monkeypatch):
    ledger = install(
        monkeypatch,
        rows={
            INVENTORY_TAB: [
                ["Bar", "Gary Teh", 1, "", ""],
                ["Bar", "Gary Teh", 2, "", ""],
                ["Bar", "Kirsten", 3, "", ""],
                ["Bar", "", 4, "", ""],
            ]
        },
    )
    dao_forms.set_providers(FakeProviders(managers=["DHL", "Kirsten", ""]))
    assert dao_forms.list_managers() == [
        {"key": "Gary%20Teh", "name": "Gary Teh"},
        {"key": "Kirsten", "name": "Kirsten"},
        {"key": "DHL", "name": "DHL"},
    ]
    assert ledger.calls[0][1] == f"'{INVENTORY_TAB}'!A5:E"
    assert ledger.calls[0][2] == dao_forms.UNFORMATTED


# -------------------------------------------------------------------------- manager


def test_manager_returns_raw_amounts_and_omits_absent_costs(monkeypatch):
    install(
        monkeypatch,
        rows={
            INVENTORY_TAB: [
                ["Bar", "Gary Teh", 10, 2.5, 25],
                ["Cocoa", "Gary Teh", 4, "", "n/a"],
                ["Bar", "Kirsten", 99, 1, 99],
            ]
        },
    )
    dao_forms.set_providers(FakeProviders())
    assert dao_forms.list_assets("Gary%20Teh") == [
        {"currency": "Bar", "amount": 10, "unit_cost": 2.5, "total_value": 25.0},
        {"currency": "Cocoa", "amount": 4},
    ]


def test_manager_key_is_decoded_a_second_time_like_decode_uri_component(monkeypatch):
    install(monkeypatch, rows={INVENTORY_TAB: [["Bar", "Gary Teh", 1, "", ""]]})
    dao_forms.set_providers(FakeProviders())
    assert dao_forms.list_assets("Gary+Teh") == []
    assert dao_forms.list_assets("Gary%2520Teh") == []
    assert len(dao_forms.list_assets("Gary%20Teh")) == 1


def test_manager_augments_from_external_ledgers_by_default(monkeypatch):
    install(monkeypatch, rows={INVENTORY_TAB: [["Bar", "Gary Teh", 1, "", ""]]})
    extra = {"currency": "[AGL1] Bar", "amount": 3, "unit_cost": 2.0, "total_value": 6.0}
    providers = FakeProviders(extra=extra)
    dao_forms.set_providers(providers)
    assert dao_forms.list_assets("Gary%20Teh") == [
        {"currency": "Bar", "amount": 1},
        extra,
    ]
    assert providers.augmented == ["Gary Teh"]


def test_manager_main_only_skips_the_external_ledgers(monkeypatch):
    install(monkeypatch, rows={INVENTORY_TAB: [["Bar", "Gary Teh", 1, "", ""]]})
    providers = FakeProviders(extra={"currency": "nope"})
    dao_forms.set_providers(providers)
    assert dao_forms.list_assets("Gary%20Teh", main_only=True) == [{"currency": "Bar", "amount": 1}]
    assert providers.augmented == []


def test_manager_tolerates_a_ragged_row(monkeypatch):
    install(monkeypatch, rows={INVENTORY_TAB: [["Bar", "Gary Teh"]]})
    dao_forms.set_providers(FakeProviders())
    assert dao_forms.list_assets("Gary%20Teh") == [{"currency": "Bar", "amount": None}]


# -------------------------------------------------------------------------- ledgers


def test_ledgers_are_empty_until_the_provider_lands(monkeypatch):
    install(monkeypatch, rows={})
    assert dao_forms.list_ledgers() == []


def test_ledgers_pass_name_and_url_through(monkeypatch):
    install(monkeypatch, rows={})
    dao_forms.set_providers(
        FakeProviders(
            configs=[
                {"ledger_name": "AGL1", "ledger_url": "https://truesight.me/agl1"},
                {"ledger_name": "AGL2"},
            ]
        )
    )
    assert dao_forms.list_ledgers() == [
        {"ledger_name": "AGL1", "ledger_url": "https://truesight.me/agl1"},
        {"ledger_name": "AGL2", "ledger_url": None},
    ]


# ------------------------------------------------------------------- all_currencies


def test_currency_weight_resolves_case_insensitively_and_needs_a_positive_value(
    monkeypatch,
):
    install(
        monkeypatch,
        rows={
            CURRENCIES_TAB: [
                currency_row("Other", 50),
                currency_row("bar a", 100),
                currency_row("Bar C", 0),
                currency_row("Bar D", "grams"),
            ]
        },
    )
    assert dao_forms._currency_weight("Bar A") == 100.0
    assert dao_forms._currency_weight("Bar C") is None
    assert dao_forms._currency_weight("Bar D") is None
    assert dao_forms._currency_weight("Missing") is None


def test_all_currencies_merges_main_and_external_ledgers(monkeypatch):
    install(
        monkeypatch,
        rows={
            INVENTORY_TAB: [
                ["Bar A", "Gary Teh", 10, "", ""],
                ["Bar A", "Kirsten", 3, "", ""],
                ["", "Gary Teh", 5, "", ""],
                ["Bar B", "Gary Teh", 0, "", ""],
            ],
            CURRENCIES_TAB: [currency_row("Bar A", 100), currency_row("Bar C", 0)],
        },
    )
    dao_forms.set_providers(
        FakeProviders(
            configs=[{"ledger_name": "AGL1", "ledger_url": "https://truesight.me/agl1"}],
            asset_rows=[("Bar A", 4), ("Bar C", 2), ("", 5), ("Bar D", 0)],
        )
    )

    payload = dao_forms.list_all_currencies()

    assert payload["status"] == "success"
    assert payload["data"]["action"] == "all_currencies"
    assert payload["data"]["total_currencies"] == 2
    currencies = payload["data"]["currencies"]
    assert [c["product_name"] for c in currencies] == ["Bar A", "Bar C"]

    bar_a = currencies[0]
    assert bar_a["total_quantity"] == 17.0
    assert bar_a["ledger"] == ""  # created by the main inventory tab, not a ledger
    assert bar_a["ledger_quantities"] == {"AGL1": 4.0}
    assert bar_a["unit_weight_g"] == 100.0

    bar_c = currencies[1]
    assert bar_c["ledger"] == "https://truesight.me/agl1"
    assert bar_c["ledger_quantities"] == {"AGL1": 2.0}
    assert bar_c["unit_weight_g"] is None


def test_all_currencies_of_an_empty_sheet_is_an_empty_list(monkeypatch):
    install(monkeypatch, rows={})
    payload = dao_forms.list_all_currencies()
    assert payload["data"]["currencies"] == []
    assert payload["data"]["total_currencies"] == 0


# ------------------------------------------------------------------ currency_fields


def test_currency_fields_dedupes_trims_and_sorts_case_insensitively(monkeypatch):
    install(
        monkeypatch,
        rows={
            CURRENCIES_TAB: [
                ["Baobab", "Para", "Brazil"],
                ["baobab", " para ", "Brazil"],
                ["", "Acre", ""],
                ["", "", ""],
            ]
        },
    )
    assert dao_forms.list_currency_fields() == {
        "action": "currency_fields",
        "farms": ["Baobab", "baobab"],
        "states": ["Acre", "Para", "para"],
        "countries": ["Brazil"],
    }


# ------------------------------------------------------------------------- dispatch


def test_dispatch_recipients(monkeypatch):
    install(monkeypatch, rows={CONTACT_TAB: [["Kirsten"]]})
    assert dao_forms.handle_query({"recipients": "1"}) == [{"key": "Kirsten", "name": "Kirsten"}]


def test_dispatch_list(monkeypatch):
    install(monkeypatch, rows={INVENTORY_TAB: [["Bar", "Gary Teh", 1, "", ""]]})
    assert dao_forms.handle_query({"list": "true"}) == [{"key": "Gary%20Teh", "name": "Gary Teh"}]


def test_dispatch_manager(monkeypatch):
    install(monkeypatch, rows={INVENTORY_TAB: [["Bar", "Gary Teh", 1, "", ""]]})
    assert dao_forms.handle_query({"manager": "Gary%20Teh"}) == [{"currency": "Bar", "amount": 1}]


def test_dispatch_manager_honours_main_only(monkeypatch):
    install(monkeypatch, rows={INVENTORY_TAB: [["Bar", "Gary Teh", 1, "", ""]]})
    providers = FakeProviders(extra={"currency": "nope"})
    dao_forms.set_providers(providers)
    assert dao_forms.handle_query({"manager": "Gary%2520Teh", "main_only": "true"}) == []
    dao_forms.handle_query({"manager": "Gary%20Teh", "main_only": "true"})
    assert providers.augmented == []


def test_dispatch_ledgers(monkeypatch):
    install(monkeypatch, rows={})
    assert dao_forms.handle_query({"ledgers": "true"}) == []


def test_dispatch_all_currencies(monkeypatch):
    install(monkeypatch, rows={})
    assert dao_forms.handle_query({"all_currencies": "true"})["status"] == "success"


def test_dispatch_currency_fields(monkeypatch):
    install(monkeypatch, rows={})
    assert dao_forms.handle_query({"currency_fields": "true"})["action"] == ("currency_fields")


def test_dispatch_without_a_parameter_returns_the_scripts_message(monkeypatch):
    install(monkeypatch, rows={})
    assert dao_forms.handle_query({}) == {"error": dao_forms.NO_PARAM_ERROR}
    assert dao_forms.handle_query(None) == {"error": dao_forms.NO_PARAM_ERROR}


def test_dispatch_order_prefers_recipients_over_list(monkeypatch):
    install(
        monkeypatch,
        rows={CONTACT_TAB: [["Kirsten"]], INVENTORY_TAB: [["Bar", "Gary Teh", 1, "", ""]]},
    )
    assert dao_forms.handle_query({"recipients": "1", "list": "true"}) == [
        {"key": "Kirsten", "name": "Kirsten"}
    ]


def test_a_sheets_error_becomes_the_scripts_error_shape(monkeypatch):
    install(monkeypatch, error=RuntimeError("no access to tab"))
    assert dao_forms.handle_query({"list": "true"}) == {
        "status": "error",
        "message": "no access to tab",
    }


def test_a_sheets_error_without_a_message_uses_the_type_name(monkeypatch):
    install(monkeypatch, error=ValueError())
    assert dao_forms.handle_query({"currency_fields": "true"}) == {
        "status": "error",
        "message": "ValueError",
    }


def test_route_exposes_the_query_string(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from truesight_dao_client.server.routes import dao_forms as route

    seen = {}

    def fake_handle(params):
        seen["params"] = params
        return {"ok": True}

    monkeypatch.setattr(route.native, "handle_query", fake_handle)

    app = FastAPI()
    app.include_router(route.router)
    client = TestClient(app)

    response = client.get("/dao/dao-forms?list=1&manager=Gary%20Teh")

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert seen["params"] == {"list": "1", "manager": "Gary Teh"}


def test_parse_float_renders_an_integral_result_as_an_int():
    assert dao_forms._parse_float("150") == 150
    assert isinstance(dao_forms._parse_float("150"), int)
    assert isinstance(dao_forms._parse_float(150.0), int)


def test_jsnum_leaves_anything_that_is_not_an_integral_float_alone():
    assert dao_forms._jsnum(2.5) == 2.5
    assert dao_forms._jsnum("150") == "150"
    assert dao_forms._jsnum(True) is True
    assert dao_forms._jsnum(7) == 7


def test_jsnum_stops_promoting_where_js_switches_to_exponent_notation():
    assert isinstance(dao_forms._jsnum(1e30), float)


def test_manager_amount_is_rendered_without_a_trailing_point_zero(monkeypatch):
    install(monkeypatch, rows={INVENTORY_TAB: [["Bar", "Gary Teh", 2.0, "", ""]]})
    payload = dao_forms.list_assets("Gary Teh", main_only=True)
    assert payload[0]["amount"] == 2
    assert isinstance(payload[0]["amount"], int)


def test_all_currencies_totals_are_integral_ints(monkeypatch):
    install(
        monkeypatch,
        rows={
            INVENTORY_TAB: [
                ["Bar", "Gary Teh", 3, "", ""],
                ["Bar", "Kirsten", 2, "", ""],
            ]
        },
    )
    bucket = dao_forms.list_all_currencies()["data"]["currencies"][0]
    assert bucket["total_quantity"] == 5
    assert isinstance(bucket["total_quantity"], int)


# --- B2: sheet error cells render as the bare code -------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("#VALUE!", "#VALUE!"),
        ("#VALUE! (Unable to parse)", "#VALUE!"),
        ("#REF! (Bad reference)", "#REF!"),
        ("#N/A (Did not find value 'x')", "#N/A"),
        ("#DIV/0! (Divide by zero)", "#DIV/0!"),
        ("#NAME? (Unknown name)", "#NAME?"),
        ("#NUM! (Result is not a number)", "#NUM!"),
        ("#SPILL! (Spill range isn't blank)", "#SPILL!"),
        ("#CALC! (Empty array)", "#CALC!"),
        ("#NULL! (Null)", "#NULL!"),
        ("#ERROR! (Parse error)", "#ERROR!"),
        # An ordinary cell is untouched -- only a recognised code is rewritten.
        ("Bar A", "Bar A"),
        ("Gary Teh", "Gary Teh"),
        # A code-like prefix that is NOT the API's "code (explanation)" form stays as-is.
        ("#REF!XYZ", "#REF!XYZ"),
        ("#VALUE", "#VALUE"),
    ],
)
def test_sheet_error_cells_render_as_the_bare_code(raw, expected):
    """``getValues()`` hands the script ``#VALUE!`` alone; the API appends the prose."""
    assert dao_forms._s(raw) == expected


def test_non_string_values_never_pass_through_the_error_code_filter():
    assert dao_forms._s(None) == ""
    assert dao_forms._s("") == ""
    assert dao_forms._s(0) == ""
    assert dao_forms._s(12) == "12"
    # JS ``(v || '').toString()``: false collapses to '', true stringifies to "true".
    assert dao_forms._s(False) == ""
    assert dao_forms._s(True) == "true"


def test_a_cell_reading_the_error_code_reaches_the_payload():
    row = ["#VALUE! (Unable to parse)", 3, "", "", ""]
    assert dao_forms._cell(row, 0) == "#VALUE!"


# --- B1: the A1 range quoting ------------------------------------------------------------


def test_a1_quotes_the_tab_title_and_doubles_an_apostrophe():
    """``getSheetByName`` never quotes; the Sheets API needs it, and an "'" must be doubled."""
    assert dao_forms._a1("Balance", "H6:J") == "'Balance'!H6:J"
    assert dao_forms._a1("Contributors' contact", "A2:R") == "'Contributors'' contact'!A2:R"
