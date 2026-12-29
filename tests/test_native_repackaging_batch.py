"""KAN-302: [REPACKAGING BATCH EVENT] native port of processRepackagingBatchesFromTelegramChatLogs."""

from __future__ import annotations

import base64
import json
import logging
import math
import re
from pathlib import Path

import pytest

from truesight_dao_client.server.native import REGISTRY
from truesight_dao_client.server.native import repackaging_batch as rb
from truesight_dao_client.server.native.base import NativeContext, NotApplicable

GOLDEN = json.loads(
    (Path(__file__).parent / "fixtures" / "repackaging_batch_golden.json").read_text("utf-8")
)
ISO = "2026-12-23T01:02:03.456Z"
_REAL_APPENDED_ROWS = rb.sheets.appended_rows


def _text(data, request_id="req-1", payload=True):
    lines = [rb.TAG, f"- Request ID: {request_id}", "- Repackaging Batch: test"]
    if payload:
        encoded = base64.b64encode(json.dumps(data).encode()).decode()
        lines.append(f"- Batch Payload (base64 JSON): {encoded}")
    return "\n".join(lines)


def _data(**over):
    data = {
        "request_id": "req-1",
        "holder_label": "Holder A",
        "inputs": [{"currency": "In", "quantity": 2, "unit_cost_usd": 1.5, "extended_cost_usd": 3}],
        "outputs": [
            {
                "suggested_currency": "Out Bar",
                "units": 3,
                "weight_display": {"amount": 50, "unit": "g"},
                "unit_cost_usd": 1,
                "line_total_usd": 3,
            }
        ],
        "totals": {"inputs_subtotal_usd": 3, "total_output_weight_grams": 150},
    }
    data.update(over)
    return data


# --- golden parity with the four GAS-written batches ---------------------------------------


@pytest.mark.parametrize("case", GOLDEN, ids=[c["request_id"][:8] for c in GOLDEN])
def test_golden_batches_match_what_apps_script_wrote(case):
    plan = rb.build_plan(json.loads(json.dumps(case["data"])), case["iso"])
    assert rb.js_json(plan.composition, indent=2) == case["composition_file"]
    assert [[str(v) for v in r] for r in plan.cc_rows] == [
        [str(v) for v in r] for r in case["currency_creation_rows"]
    ]
    assert {plan.raw_request_text} == {r[2] for r in case["currencies_rows"]}
    assert sorted((r["currency"], r["cost"]) for r in plan.currency_rows) == sorted(
        (r[0], r[1]) for r in case["currencies_rows"]
    )
    assert {r["url"] for r in plan.currency_rows} == {r[3] for r in case["currencies_rows"]}


# --- JavaScript semantics ------------------------------------------------------------------


@pytest.mark.parametrize(
    "value,expected",
    [
        (0.0, "0"),
        (-0.0, "0"),
        (5, "5"),
        (10**22, "1e+22"),
        (2.0, "2"),
        (1.5, "1.5"),
        (-2.25, "-2.25"),
        (0.00005, "0.00005"),
        (1e-7, "1e-7"),
        (1.5e-7, "1.5e-7"),
        (1e21, "1e+21"),
        (1.23e20, "123000000000000000000"),
        (1e16, "10000000000000000"),
        (math.nan, "NaN"),
        (math.inf, "Infinity"),
        (-math.inf, "-Infinity"),
        (True, "true"),
        (False, "false"),
    ],
)
def test_number_to_string(value, expected):
    assert rb.js_number_to_string(value) == expected


@pytest.mark.parametrize(
    "value,digits,expected",
    [
        (0.03125, 4, "0.0313"),  # exact tie: away from zero, unlike Python's half-even
        (-0.03125, 4, "-0.0313"),
        (-0.0, 2, "0.00"),
        (-0.00001, 4, "-0.0000"),
        (2.70831, 4, "2.7083"),
        ("12", 1, "12.0"),
        ("abc", 2, "NaN"),
        (1e21, 2, "1e+21"),
        (rb.UNDEFINED, 2, "NaN"),
    ],
)
def test_to_fixed(value, digits, expected):
    assert rb.js_to_fixed(value, digits) == expected


@pytest.mark.parametrize(
    "value,expected",
    [
        (rb.UNDEFINED, math.nan),
        (None, 0.0),
        (False, 0.0),
        (True, 1.0),
        (3, 3.0),
        ("", 0.0),
        (" 2.5 ", 2.5),
        ("Infinity", math.inf),
        ("+Infinity", math.inf),
        ("-Infinity", -math.inf),
        ("0x1F", 31.0),
        ("1e3", 1000.0),
        (".5", 0.5),
        ("1_0", math.nan),
        ("nan", math.nan),
        ([], 0.0),
        (["7"], 7.0),
        ([1, 2], math.nan),
        ({}, math.nan),
    ],
)
def test_to_number(value, expected):
    got = rb.js_to_number(value)
    assert (math.isnan(got) and math.isnan(expected)) or got == expected


def test_js_string_and_truthiness():
    assert rb.js_string(rb.UNDEFINED) == "undefined"
    assert rb.js_string(None) == "null"
    assert rb.js_string(True) == "true" and rb.js_string(False) == "false"
    assert rb.js_string([1, None, "a"]) == "1,,a"
    assert rb.js_string({"a": 1}) == "[object Object]"
    assert rb.js_string(2.0) == "2"
    assert not rb.js_truthy(0) and not rb.js_truthy(math.nan) and not rb.js_truthy("")
    assert rb.js_truthy([]) and rb.js_truthy({}) and rb.js_truthy(0.1) and rb.js_truthy("x")
    assert rb.js_or(0, "", None) is None and rb.js_or(0, "a", "b") == "a"
    assert rb.js_get([1], "x") is rb.UNDEFINED
    assert rb.is_object([]) and not rb.is_object("x")


def test_js_json_matches_json_stringify():
    obj = {
        "a": 1.0,
        "b": [],
        "c": {},
        "d": [1, {"e": None}],
        "f": rb.UNDEFINED,
        "g": "é\n",
        "h": True,
    }
    assert rb.js_json(obj) == '{"a":1,"b":[],"c":{},"d":[1,{"e":null}],"g":"é\\n","h":true}'
    assert rb.js_json(math.nan) == "null" and rb.js_json(rb.UNDEFINED) == "null"
    assert rb.js_json({"x": [1, 2]}, indent=2) == '{\n  "x": [\n    1,\n    2\n  ]\n}'


# --- parse / plan --------------------------------------------------------------------------


def test_parse_helpers():
    assert rb.is_batch_event("see " + rb.TAG) and not rb.is_batch_event(None)
    assert rb.text_request_id(_text({})) == "req-1" and rb.text_request_id("") == ""
    assert rb.decode_payload(_text({"a": 1})) == {"a": 1}
    with pytest.raises(NotApplicable):
        rb.decode_payload(_text({}, payload=False))


@pytest.mark.parametrize(
    "outputs,error",
    [
        (None, "outputs[] is required"),
        ([], "outputs[] is required"),
        ([{"suggested_currency": "  "}], "outputs[0].suggested_currency"),
        ([{"x": 1}], "outputs[0].suggested_currency"),
        ([{"suggested_currency": "a"}, 0], "outputs[1].suggested_currency"),
    ],
)
def test_outputs_are_validated(outputs, error):
    with pytest.raises(ValueError, match=re.escape(error)):
        rb.validate_outputs({"outputs": outputs})


def test_validate_outputs_rejects_a_non_dict():
    with pytest.raises(ValueError):
        rb.validate_outputs("x")


def test_plan_shapes_rows_and_text():
    plan = rb.build_plan(_data(), ISO)
    assert plan.request_id == "req-1" and plan.outcome == "recorded"
    assert plan.composition_path == "currency-compositions/req-1.json"
    assert plan.composition_url.endswith(
        "/agroverse-inventory/main/currency-compositions/req-1.json"
    )
    row = plan.cc_rows[0]
    assert row[:5] == [ISO, "req-1#0", "Out Bar", 1, "Holder A"]
    assert json.loads(row[5])["holder"] == {"key": None, "label": "Holder A"}
    assert plan.currency_rows == [
        {
            "currency": "Out Bar",
            "cost": 1,
            "raw": plan.raw_request_text,
            "url": plan.composition_url,
        }
    ]
    assert plan.raw_request_text == "\n".join(
        [
            f"[req-1] {ISO}",
            "Holder: Holder A",
            "",
            "Inputs:",
            "- In (2 × $1.5000 = $3.0000)",
            "Inputs total: $3.0000",
            "",
            "Outputs:",
            "- Out Bar (3 × 50 g → $1.0000/unit, line $3.0000)",
            "Total finished weight: 150.0 g",
        ]
    )


def test_plan_raw_text_fallbacks_and_composition_variants():
    data = {
        "request_id": 42,
        "composition": {
            "holder": {"key": "hk"},
            "inputs": [None, {"currency": "", "line_kind": "custom"}],
            "outputs": [{"suggested_currency": "X", "weight_per_unit_grams": 5}],
            "totals": {"total_output_weight_grams": 2500, "cost_per_gram_usd": 0.0012345},
            "schema_version": "3",
            "client_generated_at": "c-at",
        },
        "outputs": [
            {"suggested_currency": "X", "weight_per_unit_grams": 5, "unit_cost_usd": "n/a"}
        ],
        "conversion_proof": {"data_base64": "QUJD"},
        "raw_request_text": "   ",
    }
    plan = rb.build_plan(data, ISO)
    text = plan.raw_request_text
    assert plan.request_id == "42"
    assert "Holder: hk" in text
    assert "- ? (? × $? = $?)" in text
    assert "- ? [custom] (? × $? = $?)" in text
    assert "- X (? × 5 g → $NaN/unit, line $?)" in text
    assert "Total finished weight: 2.50 kg" in text and "Cost per gram: $0.001234" in text
    assert plan.currency_rows[0]["cost"] is None
    comp = plan.composition
    assert comp["schema_version"] == 3.0 and comp["holder"] == {"key": "hk"}
    assert comp["client"] == {"client_generated_at": "c-at"}
    assert comp["proof_of_work"] == {
        "filename": "proof",
        "mime_type": "application/octet-stream",
        "data_base64": "QUJD",
    }
    assert comp["raw_request_text"] == "   "
    assert plan.cc_rows[0][4] == "hk"
    assert "QUJD" not in plan.cc_rows[0][5]  # the proof body never reaches a sheet
    assert json.loads(plan.cc_rows[0][5])["request_id"] == 42


def test_plan_with_no_holder_and_odd_outputs():
    data = {
        "request_id": "a/b c",
        "composition": ["not", "a", "dict"],
        "totals": [1],
        "outputs": [{"suggested_currency": "Y"}, {"suggested_currency": "Z", "weight_display": {}}],
        "raw_request_text": "given text",
    }
    plan = rb.build_plan(data, ISO)
    assert plan.raw_request_text == "given text"
    assert plan.composition_path == "currency-compositions/a_b_c.json"
    assert plan.cc_rows[0][4] == "" and plan.cc_rows[0][3] == ""
    text = rb.build_raw_request_text(data, "a/b c", ISO)
    assert "Holder: (unset)" in text
    assert "- Y (? × ? → $?/unit, line $?)" in text
    assert "- Z (? × undefined undefined → $?/unit, line $?)" in text
    assert "Inputs total" not in text and "Total finished weight" not in text
    comp = rb.build_composition(data, "a/b c", ISO)
    assert comp["holder"] == {"key": None, "label": None} and comp["totals"] == [1]
    assert comp["schema_version"] == 2 and "proof_of_work" not in comp


def test_plan_totals_from_composition_and_unnamed_holder():
    data = {
        "composition": {"holder": "", "totals": {"inputs_subtotal_usd": 1}},
        "outputs": [{"suggested_currency": "Y", "units": 0}],
    }
    plan = rb.build_plan(data, ISO)
    assert len(plan.request_id) == 36  # no id anywhere: a uuid, as Utilities.getUuid()
    assert "Inputs total: $1.0000" in plan.raw_request_text
    assert "Holder: (unset)" in plan.raw_request_text
    assert rb.composition_path("").startswith("currency-compositions/")


def test_sanitize_keeps_a_proof_without_body():
    data = {"conversion_proof": {"filename": "f.png"}}
    assert rb.sanitize(data) == data
    out = rb.sanitize({"conversion_proof": {"data_base64": "x", "mime_type": "image/png"}})
    assert out["conversion_proof"] == {
        "filename": None,
        "mime_type": "image/png",
        "note": "body_stored_in_github_currency_compositions_json_only",
    }


# --- sheet + GitHub fakes ------------------------------------------------------------------


class FakeSheets:
    def __init__(self):
        self.cc = [["req-old#0"], [], ["other"]]
        self.currencies = [["Currencies", "Price"], ["B cur", 1], ["A cur"], [" A cur "]]
        self.appends = []
        self.updates = []
        self.sorts = []
        self.fail = set()
        self.landed = None

    def get_values(self, sid, rng, **k):
        if rng == f"'{rb.CC_TAB}'!B2:B":
            return self.cc
        if rng == f"'{rb.CURRENCIES_TAB}'!A1:ZZ":
            return self.currencies
        if rng == f"'{rb.CURRENCIES_TAB}'!A2:A":
            if "list" in self.fail:
                raise RuntimeError("list")
            return [r[:1] for r in self.currencies[1:]] + [[]]
        raise AssertionError(rng)

    def append_rows(self, sid, rng, rows, **k):
        if sid == rb.OPS_SHEET_ID:
            if "cc" in self.fail:
                raise RuntimeError("cc")
            assert rng == f"'{rb.CC_TAB}'!A:F"
            self.appends.append(("cc", rows))
            return {}
        assert rng == f"'{rb.CURRENCIES_TAB}'!A:B"
        assert k.get("key_path") == "ledger.json"  # protected tab: ledger-manager SA
        if "currencies" in self.fail:
            raise RuntimeError("currencies")
        self.appends.append(("currencies", rows))
        self.currencies.extend(list(r) for r in rows)
        n = len(self.currencies)
        first = n - len(rows) + 1
        return {"updates": {"updatedRange": f"'Currencies'!A{first}:B{n}"}}

    def appended_rows(self, resp):
        if self.landed is not None:
            return self.landed
        return _REAL_APPENDED_ROWS(resp)

    def batch_update(self, sid, data, **k):
        self.updates.append(data)

    def sort_range(self, sid, tab, end_row_index, end_column_index, **k):
        self.sorts.append((tab, end_row_index, end_column_index))


class FakeResp:
    def __init__(self, status, body=None):
        self.status_code = status
        self._body = body or {}

    def json(self):
        return self._body


class FakeGitHub:
    def __init__(self):
        self.gets = []
        self.puts = []
        self.get_status = {}
        self.put_status = 201

    def get(self, url, headers, params, timeout):
        self.gets.append(url)
        status = self.get_status.get(url.rsplit("/", 1)[-1], 404)
        return FakeResp(status, {"sha": "old-sha"})

    def put(self, url, headers, json, timeout):
        self.puts.append((url, json))
        return FakeResp(self.put_status, {"content": {"sha": "new-sha"}})


class _Settings:
    github_pat = "pat"
    google_sa_json_ledger = "ledger.json"


@pytest.fixture
def fs(monkeypatch):
    f = FakeSheets()
    for name in ("get_values", "append_rows", "appended_rows", "batch_update", "sort_range"):
        monkeypatch.setattr(rb.sheets, name, getattr(f, name))
    monkeypatch.setattr(rb, "_now_iso", lambda: ISO)
    return f


@pytest.fixture
def gh(monkeypatch):
    g = FakeGitHub()
    monkeypatch.setattr(rb, "requests", g)
    monkeypatch.setattr(rb, "get_settings", lambda: _Settings())
    return g


def _ctx(text, dry_run=False):
    return NativeContext(
        text=text, flow=rb.FLOW, mode="shadow" if dry_run else "on", dry_run=dry_run
    )


# --- dedupe --------------------------------------------------------------------------------


def test_request_id_exists_matches_exact_or_prefix(fs):
    fs.cc.append(["req-9"])
    assert rb.request_id_exists("req-old") and rb.request_id_exists(" req-9 ")
    assert not rb.request_id_exists("req") and not rb.request_id_exists("")
    assert rb.seen(_text({}, request_id="req-old")) and not rb.seen(_text({}))
    assert rb.dedupe_key(_text({})) == "req-1"


# --- handle --------------------------------------------------------------------------------


def test_handle_writes_everything_in_order(fs, gh):
    plan = rb.handle(_ctx(_text(_data())))
    assert plan.outcome == "recorded"
    assert [kind for kind, _ in fs.appends] == ["cc", "currencies"]
    assert fs.appends[1][1] == [["Out Bar", 1]]
    assert fs.updates == [
        [
            {
                "range": "'Currencies'!N5:O5",
                "values": [[plan.raw_request_text, plan.composition_url]],
            }
        ]
    ]
    assert fs.sorts == [("Currencies", 5, 15)]
    listing = json.loads(base64.b64decode(gh.puts[0][1]["content"]))
    assert listing == {
        "generatedAt": ISO,
        "source": "repackaging_currency_ingest",
        "currencies": ["A cur", "B cur", "Out Bar"],
    }
    assert gh.puts[0][0].endswith("/contents/currencies.json")
    assert "sha" not in gh.puts[0][1]
    comp_put = gh.puts[1][1]
    assert comp_put["message"] == "chore(inventory): repackaging composition req-1"
    assert base64.b64decode(comp_put["content"]).decode() == rb.js_json(plan.composition, indent=2)
    assert plan.results["currencies_rows_added"] == 1
    assert plan.results["github"] == {"ok": True, "message": "committed", "sha": "new-sha"}


def test_existing_file_is_replaced_with_its_sha(fs, gh):
    gh.get_status["currencies.json"] = 200
    rb.handle(_ctx(_text(_data())))
    assert gh.puts[0][1]["sha"] == "old-sha"


def test_dry_run_and_duplicates_write_nothing(fs, gh):
    plan = rb.handle(_ctx(_text(_data()), dry_run=True))
    assert plan.outcome == "recorded" and fs.appends == [] and gh.puts == []
    dup = rb.handle(_ctx(_text(_data(), request_id="req-old")))
    assert dup.outcome == "duplicate" and fs.appends == []
    dup = rb.handle(_ctx(_text(_data(request_id="req-old"), request_id="fresh")))
    assert dup.outcome == "duplicate" and dup.request_id == "req-old" and fs.appends == []


def test_payload_without_request_id_takes_the_texts(fs, gh):
    data = _data()
    del data["request_id"]
    plan = rb.handle(_ctx(_text(data, request_id="from-text")))
    assert plan.request_id == "from-text"


def test_not_applicable_and_bad_payloads(fs, gh):
    with pytest.raises(NotApplicable):
        rb.handle(_ctx("hello"))
    with pytest.raises(NotApplicable):
        rb.handle(_ctx(rb.TAG + "\n- Holder: x"))
    with pytest.raises(NotApplicable):
        rb.handle(_ctx(_text({}, payload=False)))
    bad = (
        rb.TAG
        + "\n- Request ID: r\n- Batch Payload (base64 JSON): "
        + base64.b64encode(b"[1]").decode()
    )
    with pytest.raises(ValueError, match="not a JSON object"):
        rb.handle(_ctx(bad))
    with pytest.raises(ValueError):
        rb.handle(_ctx(_text(_data(outputs=[]))))


def test_currency_creation_failure_raises_so_apps_script_runs(fs, gh):
    fs.fail.add("cc")
    with pytest.raises(RuntimeError):
        rb.handle(_ctx(_text(_data())))
    assert gh.puts == []


def test_failures_after_the_marker_are_logged_never_raised(fs, gh, caplog, monkeypatch):
    fs.fail.update({"currencies", "list"})
    gh.put_status = 422
    with caplog.at_level(logging.ERROR, logger=rb.logger.name):
        plan = rb.handle(_ctx(_text(_data())))
    assert plan.results["currencies_rows_added"] == 0
    assert plan.results["github"] == {"ok": False, "message": "RuntimeError"}
    assert plan.results["github_composition"] == {
        "ok": False,
        "message": "GitHub PUT failed: HTTP 422",
    }
    assert "Currencies write failed" in caplog.text and "github_composition failed" in caplog.text

    def boom(*a, **k):
        raise OSError("net")

    monkeypatch.setattr(rb, "put_github_json", boom)
    fs.fail.clear()
    plan = rb.handle(_ctx(_text(_data(request_id="req-2"), request_id="req-2")))
    assert plan.results["github_composition"] == {"ok": False, "message": "OSError"}


def test_a_short_append_report_is_a_currencies_failure(fs, gh, caplog):
    fs.landed = []
    with caplog.at_level(logging.ERROR, logger=rb.logger.name):
        plan = rb.handle(_ctx(_text(_data())))
    assert plan.results["currencies_rows_added"] == 0 and fs.updates == []


def test_sort_skipped_on_a_header_only_tab(fs, gh, monkeypatch):
    fs.currencies = []
    real = fs.get_values

    def header_only(sid, rng, **k):
        if rng == f"'{rb.CURRENCIES_TAB}'!A1:ZZ":
            return [["Currencies"]]
        return real(sid, rng, **k)

    monkeypatch.setattr(rb.sheets, "get_values", header_only)
    rb.handle(_ctx(_text(_data())))
    assert fs.sorts == []


def test_github_missing_pat_and_get_error(gh, monkeypatch):
    class NoPat:
        github_pat = ""

    monkeypatch.setattr(rb, "get_settings", lambda: NoPat())
    assert rb.put_github_json("a.json", "m", {}) == {"ok": False, "message": "PAT missing"}
    monkeypatch.setattr(rb, "get_settings", lambda: _Settings())
    gh.get_status["a.json"] = 500
    assert rb.put_github_json("a.json", "m", {}) == {
        "ok": False,
        "message": "GitHub GET failed: HTTP 500",
    }
    assert rb._encode_path("/dir//a b#.json") == "dir/a%20b%23.json"


def test_now_iso_shape():
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z", rb._now_iso())


def test_registered():
    spec = REGISTRY["repackaging_batch"]
    assert spec is rb.SPEC and spec.claim is None and spec.seen is rb.seen
    assert spec.replaces_actions == ("processRepackagingBatchesFromTelegramChatLogs",)
