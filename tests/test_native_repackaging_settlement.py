"""[REPACKAGING SETTLEMENT EVENT] native port (KAN-303).

GAS source: agroverse-inventory gas/repackaging-currency-ingest/Code.gs
processPostRepackagingCleanup_. Expectations are what that function writes.
"""

from __future__ import annotations

import io
import json

import pytest

from truesight_dao_client.server.native import REGISTRY
from truesight_dao_client.server.native import repackaging_settlement as rs
from truesight_dao_client.server.native.base import IntakeMeta, NativeContext, NotApplicable

URL = "https://raw.githubusercontent.com/TrueSightDAO/agroverse-inventory/main/currency-compositions/rid-1.json"
NOW = "12/22/2026 10:00:00"
ISO = "2026-12-22T18:00:00.000Z"
META = IntakeMeta(text="", update_id="Edgar_20261222180000_001", message_id="m")

COMPOSITION = {
    "request_id": "rid-1",
    "inputs": [
        {"line_kind": "from_holder_inventory", "currency": "Nibs KG", "quantity": "2"},
        {"line_kind": "from_holder_inventory", "currency": "Labels", "quantity": 1.5},
        {"line_kind": "from_holder_inventory", "currency": "Zero", "quantity": "0"},
        {"line_kind": "external_purchase", "currency": "Boxes", "quantity": 3},
        {"line_kind": "external_purchase", "quantity": 3},
    ],
    "outputs": [
        {"suggested_currency": "Bar 50g | Oscar", "units": 40, "unit_cost_usd": "2.085"},
        {"suggested_currency": "Unused", "units": "0"},
    ],
}
CURRENCIES = [
    ["Currency"],
    ["Bar 50g | Oscar", "", "", "", "", "", "", "", "", "", "", "", ""],
    ["Unused", "", "TRUE", "", "x", "x", "x", "x", "x", "x", "", "", "sku"],
]


def _text(**over) -> str:
    fields = {
        "Composition URL": URL,
        "Holder Name": "Kirsten Ritschel",
        "Farm Name": "Oscar's Farm, Bahia",
        "State": "Bahia",
        "Country": "Brazil",
        "Year": "2024",
        "Landing Page": "https://agroverse.shop/shipments/agl4",
        "Ledger URL": "https://example.com/ledger",
        "SKU Mapping": '{"Nope":"x","Oscar":"sku-oscar"}',
    }
    fields.update(over)
    lines = [rs.TAG] + [f"- {k}: {v}" for k, v in fields.items() if v is not None]
    return "\n".join(lines + ["--------", "My Digital Signature: PK"])


class FakeSheets:
    def __init__(self):
        self.currencies = [list(r) for r in CURRENCIES]
        self.records = []
        self.ledger = []
        self.updates = []
        self.appended = []
        self.cells = {}
        self.chat_a = [["h"], [META.update_id]]
        self.chat_r = [["h"], [rs.PROCESSED_MARKER]]
        self.fail = set()

    def get_values(self, sid, rng, **k):
        if rng.startswith("'Currencies'"):
            return self.currencies
        if rng == "'Repackaging Settlement'!N2:N":
            return self.records
        raise AssertionError(rng)

    def batch_get(self, sid, ranges, **k):
        return [self.chat_a, self.chat_r]

    def append_rows(self, sid, rng, rows, **k):
        assert sid == rs.MAIN_LEDGER_ID and rng == "'offchain transactions'!A:E"
        if "ledger" in self.fail:
            raise RuntimeError("ledger")
        self.ledger.extend(rows)

    def batch_update(self, sid, data, **k):
        if "currencies" in self.fail:
            raise RuntimeError("cur")
        self.updates.extend(data)

    def append_row(self, sid, rng, row, **k):
        assert sid == rs.OPS_SHEET_ID and rng == "'Repackaging Settlement'!A:O"
        if "record" in self.fail:
            raise RuntimeError("rec")
        self.appended.append(row)

    def update_cell_raw(self, sid, rng, value, **k):
        self.cells[rng] = value


@pytest.fixture
def fs(monkeypatch):
    f = FakeSheets()
    for name in (
        "get_values",
        "batch_get",
        "append_rows",
        "batch_update",
        "append_row",
        "update_cell_raw",
    ):
        monkeypatch.setattr(rs.sheets, name, getattr(f, name))
    monkeypatch.setattr(rs, "_now_ledger", lambda: NOW)
    monkeypatch.setattr(rs, "_now_iso", lambda: ISO)
    monkeypatch.setattr(rs, "fetch_composition", lambda url: json.loads(json.dumps(COMPOSITION)))
    return f


def _ctx(text, dry_run=False, intake=META):
    return NativeContext(
        text=text, flow=rs.FLOW, mode="shadow" if dry_run else "on", dry_run=dry_run, intake=intake
    )


# --- pure -----------------------------------------------------------------------------------


def test_js_helpers():
    assert rs.js_parse_float_or_zero("2.5kg") == 2.5 and rs.js_parse_float_or_zero(" .5") == 0.5
    assert rs.js_parse_float_or_zero("x") == 0 and rs.js_parse_float_or_zero(None) == 0
    assert rs.js_parse_float_or_zero(3) == 3 and rs.js_parse_float_or_zero(True) == 0
    assert rs.js_parse_float_or_zero(float("nan")) == 0
    assert rs.js_str(2.0) == "2" and rs.js_str(1.649) == "1.649" and rs.js_str(None) == "undefined"
    assert rs.js_str(True) == "true" and rs.js_str(False) == "false" and rs.js_str(7) == "7"


def test_parse_and_flag_defaults():
    p = rs.parse(
        _text(
            **{"Deplete Inputs": "FALSE", "Add Output Locations": "", "Rebuild Inventory": "true"}
        )
    )
    assert p.composition_url == URL and p.holder_name == "Kirsten Ritschel"
    assert (p.deplete_inputs, p.add_output_locations, p.set_currencies_metadata) == (
        False,
        True,
        True,
    )
    assert rs.parse(None) == rs.Payload()


def test_resolve_sku():
    assert rs.resolve_sku("Bar | Oscar", '{"Oscar":"a","Bar":"b"}') == "a"
    assert rs.resolve_sku("Bar", '{"Oscar":"a"}') is None
    assert rs.resolve_sku("", '{"a":"b"}') is None and rs.resolve_sku("x", "") is None
    assert rs.resolve_sku("x", "not json") is None and rs.resolve_sku("x", "[1]") is None


def test_request_id():
    assert rs.request_id({"request_id": "r"}, URL) == "r"
    assert rs.request_id({}, URL) == "rid-1"
    assert rs.request_id({}, "") == "unknown"
    assert rs.request_id({}, "https://x/") == "unknown"


def test_is_settlement_and_registration():
    assert rs.is_settlement("\n" + rs.TAG) and not rs.is_settlement("see " + rs.TAG)
    spec = REGISTRY["repackaging_settlement"]
    assert spec is rs.SPEC and spec.intake_marker == "PROCESSED:REPACKAGING_SETTLEMENT"
    assert spec.replaces_actions == ("processPostRepackagingCleanup",)
    assert rs.dedupe_key(_text()) == URL


def test_build_plan_matches_gas():
    plan = rs.build_plan(rs.parse(_text()), COMPOSITION, CURRENCIES, NOW, ISO, 14628)
    h, u = "Kirsten Ritschel", URL
    assert plan.ledger_rows == [
        [NOW, f"{rs.TAG} consumed 2 Nibs KG (holder {h}, composition {u})", h, -2, "Nibs KG"],
        [NOW, f"{rs.TAG} consumed 1.5 Labels (holder {h}, composition {u})", h, -1.5, "Labels"],
        [
            NOW,
            f"{rs.TAG} produced 40 Bar 50g | Oscar @ $2.085/unit (holder {h}, composition {u})",
            h,
            40,
            "Bar 50g | Oscar",
        ],
    ]
    assert plan.currency_cells == {
        "C2": "TRUE",
        "E2": "https://agroverse.shop/shipments/agl4",
        "F2": "https://example.com/ledger",
        "G2": "Oscar's Farm, Bahia",
        "H2": "Bahia",
        "I2": "Brazil",
        "J2": "2024",
        "M2": "sku-oscar",
    }
    assert plan.log[:5] == [
        f"Depleted Nibs KG by 2 (substrate row appended, holder {h})",
        f"Depleted Labels by 1.5 (substrate row appended, holder {h})",
        "Skipped input (not from_holder_inventory): Boxes",
        "Skipped input (not from_holder_inventory): unknown",
        "Added output: Bar 50g | Oscar x40 @ $2.085 (substrate row appended)",
    ]
    assert plan.log[-1] == "Currencies[Bar 50g | Oscar] M: set SKU=sku-oscar"
    rec = plan.record_row
    assert rec[:2] == [ISO, "rid-1"] and rec[10:14] == [
        5,
        2,
        '{"Nope":"x","Oscar":"sku-oscar"}',
        14628,
    ]
    assert json.loads(rec[14]) == {"log": plan.log, "errors": []}
    assert '","' in rec[14]  # compact JSON.stringify separators


def test_flags_off_and_filled_currency_rows():
    p = rs.parse(
        _text(**{"Deplete Inputs": "false", "Add Output Locations": "false", "SKU Mapping": None})
    )
    plan = rs.build_plan(p, COMPOSITION, CURRENCIES, NOW, ISO, 1)
    assert plan.ledger_rows == [] and "M2" not in plan.currency_cells
    p = rs.parse(_text(**{"Set Currencies Metadata": "false"}))
    assert rs.build_plan(p, COMPOSITION, CURRENCIES, NOW, ISO, 1).currency_cells == {}
    filled = [
        ["h"],
        ["Bar 50g | Oscar", "", "false", "", "e", "f", "g", "h", "i", "j", "", "", "m"],
    ]
    plan = rs.build_plan(rs.parse(_text()), COMPOSITION, filled, NOW, ISO, 1)
    assert plan.currency_cells == {"C2": "TRUE"}
    plan = rs.build_plan(
        rs.parse(_text(**{"SKU Mapping": '{"Q":"z"}'})), COMPOSITION, CURRENCIES, NOW, ISO, 1
    )
    assert "M2" not in plan.currency_cells


# --- handle ---------------------------------------------------------------------------------


def test_handle_writes_ledger_currencies_and_record(fs):
    plan = rs.handle(_ctx(_text()))
    assert fs.ledger == plan.ledger_rows and len(fs.ledger) == 3
    assert {u["range"] for u in fs.updates} == {f"'Currencies'!{a}" for a in plan.currency_cells}
    assert fs.appended == [plan.record_row] and plan.record_row[13] == 2


def test_handle_with_metadata_off_skips_the_currencies_read(fs):
    fs.currencies = None
    plan = rs.handle(_ctx(_text(**{"Set Currencies Metadata": "false"})))
    assert fs.updates == [] and plan.currency_cells == {}


def test_handle_with_nothing_to_book(fs):
    rs.handle(_ctx(_text(**{"Deplete Inputs": "false", "Add Output Locations": "false"})))
    assert fs.ledger == [] and fs.appended


def test_dry_run_writes_nothing(fs):
    plan = rs.handle(_ctx(_text(), dry_run=True, intake=None))
    assert plan.record_row[13] == 0 and fs.ledger == fs.appended == fs.updates == []


def test_already_recorded_row_is_not_booked_twice(fs):
    fs.records = [["5"], ["2"]]
    rs.handle(_ctx(_text()))
    assert fs.ledger == [] and fs.appended == []


@pytest.mark.parametrize(
    "text,exc",
    [
        ("[CONTRIBUTION EVENT] nothing here", NotApplicable),
        (_text(**{"Holder Name": None}), RuntimeError),
        (_text(**{"Composition URL": "http://169.254.169.254/latest"}), NotApplicable),
    ],
)
def test_refusals(fs, text, exc):
    with pytest.raises(exc):
        rs.handle(_ctx(text))
    assert fs.ledger == []


def test_now_helper_shapes():
    import re

    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", rs._now_iso())
    assert re.fullmatch(r"\d\d/\d\d/\d{4} \d\d:\d\d:\d\d", rs._now_ledger())


def test_the_intake_row_is_found_past_other_rows(fs):
    fs.chat_a = [["h"], ["other"], [META.update_id]]
    assert rs.handle(_ctx(_text())).record_row[13] == 3


def test_on_mode_needs_the_intake_row(fs):
    with pytest.raises(RuntimeError):
        rs.handle(_ctx(_text(), intake=None))
    fs.chat_a = [["h"]]
    with pytest.raises(RuntimeError):
        rs.handle(_ctx(_text()))


def test_a_ledger_failure_raises_before_anything_else(fs):
    fs.fail.add("ledger")
    with pytest.raises(RuntimeError):
        rs.handle(_ctx(_text()))
    assert fs.updates == [] and fs.appended == []


def test_failures_after_the_ledger_never_raise(fs, caplog):
    fs.fail |= {"currencies", "record"}
    rs.handle(_ctx(_text()))
    assert len(fs.ledger) == 3
    assert "Currencies metadata not written (RuntimeError)" in caplog.text
    assert "record for row 2 not written (RuntimeError)" in caplog.text


# --- fetch ----------------------------------------------------------------------------------


class _Resp(io.BytesIO):
    def __init__(self, body, status=200):
        super().__init__(body)
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_fetch_composition(monkeypatch):
    seen = {}

    def fake(req, timeout):
        seen["ua"], seen["t"] = req.get_header("User-agent"), timeout
        return _Resp(json.dumps(COMPOSITION).encode())

    monkeypatch.setattr(rs.urllib.request, "urlopen", fake)
    assert rs.fetch_composition(URL)["request_id"] == "rid-1"
    assert seen == {"ua": "dao-protocol-edgar", "t": rs.FETCH_TIMEOUT_S}


@pytest.mark.parametrize(
    "body,status",
    [(b"{}", 200), (b'{"inputs": [], "outputs": {}}', 200), (b"[]", 200), (b"{}", 404)],
)
def test_fetch_composition_rejects(monkeypatch, body, status):
    monkeypatch.setattr(rs.urllib.request, "urlopen", lambda req, timeout: _Resp(body, status))
    with pytest.raises(RuntimeError):
        rs.fetch_composition(URL)


def test_allowed_hosts():
    assert rs._allowed(URL)
    assert not rs._allowed(URL.replace("https", "http"))
    assert not rs._allowed("https://example.com/x.json")


# --- claim / release / open_claims -------------------------------------------------------------


def test_claim():
    rs.claim(IntakeMeta(text=_text(), update_id="u", message_id="m"))
    for text in (
        "see " + rs.TAG,
        _text(**{"Holder Name": None}),
        _text(**{"Composition URL": "https://evil.org/c.json"}),
    ):
        with pytest.raises(NotApplicable):
            rs.claim(IntakeMeta(text=text, update_id="u", message_id="m"))


def test_release(fs, caplog):
    rs.release(META)
    assert fs.cells == {"'Telegram Chat Logs'!R2": ""}
    fs.cells.clear()
    fs.chat_r = [["h"]]
    rs.release(META)
    assert fs.cells == {}
    rs.release(IntakeMeta(text="", update_id="absent", message_id=""))
    assert "no intake row to release" in caplog.text


def test_open_claims(fs):
    fs.chat_a = [["h"], ["Edgar_1"], ["Edgar_2"], ["9"], ["Edgar_3"], ["Edgar_4"]]
    fs.chat_r = [["h"], [rs.PROCESSED_MARKER], [rs.PROCESSED_MARKER], [rs.PROCESSED_MARKER], [""]]
    fs.records = [["3"]]
    assert rs.open_claims() == ["Edgar_1"]
