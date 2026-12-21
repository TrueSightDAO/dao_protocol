"""[KAN-306 / R1] scripts/asset_verify_parity_diff.py -- READ parity evidence.

R1 needs no shadow log: its evidence is a response diff of every assetVerify query form
between the live Apps Script and Edgar. The exit code IS the gate (0 match / 1 mismatch /
2 nothing compared), so it is asserted directly.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "asset_verify_parity_diff.py"
SIG = "MIICIjANBgkqhkiG9w0BAQEFAAOCAg8AMI"


@pytest.fixture(scope="module")
def cli():
    spec = importlib.util.spec_from_file_location("asset_verify_parity_diff", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --- discover_signatures ----------------------------------------------------------------


def test_discover_prefers_the_contact_sheet_and_honours_the_limit(cli, monkeypatch):
    contact = [
        ["", "", "", "", "", "", "", "", "", "", "", "", "", "", "", "", "", SIG],
        ["", "", "", "", "", "", "", "", "", "", "", "", "", "", "", "", "", SIG + "2"],
    ]
    monkeypatch.setattr(cli.sheets, "get_values", lambda sid, rng: contact)
    assert cli.discover_signatures(limit=1) == [SIG]


def test_discover_dedupes_and_skips_short_rows(cli, monkeypatch):
    contact = [["short"], [""] * 17, ["x"] * 17, [""] * 17 + [SIG], [""] * 17 + [SIG]]
    calls = []

    def fake(sid, rng):
        calls.append(rng)
        return contact if len(calls) == 1 else []

    monkeypatch.setattr(cli.sheets, "get_values", fake)
    assert cli.discover_signatures(limit=5) == [SIG]
    assert cli.SIGNATURES_TAB in calls[1]


def test_discover_falls_through_to_active_digital_signatures(cli, monkeypatch):
    contact = [["short"]]
    digital = [
        ["A", "", "", "REVOKED", SIG + "r"],
        ["B", "", "", "ACTIVE", SIG + "a"],
        ["C"],
        ["D", "", "", "ACTIVE", SIG + "a"],
    ]
    calls = []

    def fake(sid, rng):
        calls.append(rng)
        return contact if len(calls) == 1 else digital

    monkeypatch.setattr(cli.sheets, "get_values", fake)
    assert cli.discover_signatures(limit=5) == [SIG + "a"]


def test_discover_stops_at_the_limit_in_the_digital_sheet(cli, monkeypatch):
    digital = [["B", "", "", "ACTIVE", SIG + "a"], ["C", "", "", "ACTIVE", SIG + "b"]]
    calls = []

    def fake(sid, rng):
        calls.append(rng)
        return [] if len(calls) == 1 else digital

    monkeypatch.setattr(cli.sheets, "get_values", fake)
    assert cli.discover_signatures(limit=1) == [SIG + "a"]


# --- build_forms ------------------------------------------------------------------------


def test_build_forms_covers_the_error_paths_without_any_signature(cli):
    labels = [label for label, _ in cli.build_forms([])]
    assert labels == ["no params", "unknown signature"]


def test_build_forms_adds_the_three_forms_per_signature(cli):
    forms = cli.build_forms([SIG])
    assert [label for label, _ in forms][2:] == [
        f"signature={SIG[:12]}...",
        f"signature={SIG[:12]}...&full=1",
        f"signature={SIG[:12]}...&full=true",
    ]
    assert forms[3][1] == {"signature": SIG, "full": "1"}
    assert forms[4][1] == {"signature": SIG, "full": "true"}


# --- normalize --------------------------------------------------------------------------


def test_normalize_rounds_floats_sorts_keys_and_keeps_bools(cli):
    assert cli.normalize({"b": 1, "a": [1.0000001, True, "x"]}) == {
        "a": [1.0, True, "x"],
        "b": 1.0,
    }


def test_normalize_keeps_a_bool_a_bool(cli):
    assert cli.normalize({"flag": True})["flag"] is True


# --- fetch_json -------------------------------------------------------------------------


class _FakeUrlopen:
    def __init__(self, seen, payload):
        self._seen = seen
        self._payload = payload

    def __call__(self, url, timeout=None):
        self._seen.update(url=url, timeout=timeout)
        return self

    def read(self):
        return json.dumps(self._payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False


def test_fetch_json_encodes_params(cli, monkeypatch):
    seen = {}
    monkeypatch.setattr(cli.urllib.request, "urlopen", _FakeUrlopen(seen, {"ok": 1}))
    assert cli.fetch_json("https://h/p", {"signature": SIG, "full": "true"}, 7) == {"ok": 1}
    assert seen["url"].startswith("https://h/p?signature=")
    assert "&full=true" in seen["url"]
    assert seen["timeout"] == 7


def test_fetch_json_with_no_params_sends_the_bare_url(cli, monkeypatch):
    seen = {}
    monkeypatch.setattr(cli.urllib.request, "urlopen", _FakeUrlopen(seen, {"error": "x"}))
    cli.fetch_json("https://h/p", {})
    assert seen["url"] == "https://h/p"


# --- compare ----------------------------------------------------------------------------


def test_compare_marks_a_match(cli):
    rows = cli.compare([("f", {"signature": "s"})], lambda p: {"a": 1}, lambda p: {"a": 1})
    assert rows[0]["match"] is True
    assert rows[0]["note"] == ""


def test_compare_reports_the_differing_keys(cli):
    rows = cli.compare([("f", {})], lambda p: {"a": 1}, lambda p: {"a": 2})
    assert rows[0]["match"] is False
    assert rows[0]["note"] == "a: GAS=1.0 Edgar=2.0"


def test_compare_reports_a_non_dict_difference(cli):
    rows = cli.compare([("f", {})], lambda p: {"a": 1}, lambda p: [1])
    assert "GAS {" in rows[0]["note"]


def test_compare_records_a_gas_fetch_failure(cli):
    def boom(params):
        raise RuntimeError("gas down")

    rows = cli.compare([("f", {})], boom, lambda p: {"a": 1})
    assert rows[0]["match"] is False
    assert rows[0]["note"] == "GAS fetch failed: gas down"


def test_compare_records_an_edgar_fetch_failure(cli):
    def boom(params):
        raise RuntimeError("edgar down")

    rows = cli.compare([("f", {})], lambda p: {"a": 1}, boom)
    assert rows[0]["note"] == "Edgar fetch failed: edgar down"


def test_compare_joins_both_fetch_failures(cli):
    def boom(params):
        raise RuntimeError("down")

    rows = cli.compare([("f", {})], boom, boom)
    assert rows[0]["note"] == "GAS fetch failed: down; Edgar fetch failed: down"


def test_difference_falls_back_when_no_key_differs(cli):
    assert cli._difference({"a": 1}, {"a": 1}) == "bodies differ"


def test_difference_handles_a_missing_key_on_one_side(cli):
    assert cli._difference({"a": 7}, {}) == "a: GAS=7 Edgar=None"


# --- render_table / _brief --------------------------------------------------------------


def test_render_table_prints_a_markdown_row_per_form(cli):
    rows = [
        {"form": "f", "gas": {"a": 1}, "edgar": {"a": 1}, "match": True, "note": ""},
        {"form": "g", "gas": None, "edgar": {"a": 1}, "match": False, "note": "boom"},
    ]
    table = cli.render_table(rows)
    assert table.splitlines()[0] == "| query form | GAS | Edgar | match | note |"
    assert "✅" in table.splitlines()[2]
    assert "❌" in table.splitlines()[3]
    assert "boom" in table.splitlines()[3]


def test_brief_truncates_a_long_body(cli):
    assert cli._brief({"a": "x" * 200}).endswith("...")
    assert len(cli._brief({"a": "x" * 200})) == 90


# --- signature_plan ---------------------------------------------------------------------


def test_signature_plan_passes_through_when_stamping_is_allowed(cli):
    assert cli.signature_plan([SIG], allow_stamping=True) == [SIG]


def test_signature_plan_passes_through_an_empty_list(cli):
    assert cli.signature_plan([], allow_stamping=False) == []


def test_signature_plan_drops_a_digital_only_signature(cli, monkeypatch, capsys):
    contact = [["n"] * 17 + [SIG]]
    monkeypatch.setattr(cli.sheets, "get_values", lambda sid, rng: contact)
    assert cli.signature_plan([SIG + "other"], allow_stamping=False) == []
    assert "refusing to stamp" in capsys.readouterr().err


def test_signature_plan_keeps_a_contact_sheet_signature(cli, monkeypatch):
    monkeypatch.setattr(cli.sheets, "get_values", lambda sid, rng: [["short"], ["n"] * 17 + [SIG]])
    assert cli.signature_plan([SIG, SIG + "other"], allow_stamping=False) == [SIG]


# --- main -------------------------------------------------------------------------------


def test_main_lists_the_forms(cli, capsys):
    assert cli.main(["--list-forms", "--signatures", SIG, "--allow-stamping"]) == 0
    out = capsys.readouterr().out
    assert "no params (none)" in out
    assert "full=true" in out


def test_main_returns_zero_when_every_form_matches(cli, monkeypatch):
    monkeypatch.setattr(cli, "fetch_json", lambda url, params, timeout: {"ok": 1})
    rc = cli.main(["--signatures", SIG, "--allow-stamping"])
    assert rc == 0


def test_main_returns_one_on_a_mismatch(cli, monkeypatch):
    def fake(url, params, timeout):
        return {"ok": 1} if "127.0.0.1" in url else {"ok": 2}

    monkeypatch.setattr(cli, "fetch_json", fake)
    assert cli.main(["--signatures", SIG, "--allow-stamping"]) == 1


def test_main_returns_two_when_nothing_could_be_compared(cli, monkeypatch, capsys):
    def boom(url, params, timeout):
        raise RuntimeError("no route")

    monkeypatch.setattr(cli, "fetch_json", boom)
    assert cli.main(["--signatures", SIG, "--allow-stamping"]) == 2
    assert "nothing could be compared" in capsys.readouterr().err


def test_main_emits_json_when_asked(cli, monkeypatch, capsys):
    monkeypatch.setattr(cli, "fetch_json", lambda url, params, timeout: {"ok": 1})
    cli.main(["--signatures", SIG, "--allow-stamping", "--json", "--timeout", "5"])
    rows = json.loads(capsys.readouterr().out)
    assert rows[0]["form"] == "no params"


def test_main_discovers_signatures_when_none_are_given(cli, monkeypatch):
    monkeypatch.setattr(cli, "discover_signatures", lambda limit: [SIG])
    monkeypatch.setattr(cli, "signature_plan", lambda signatures, allow_stamping: signatures)
    monkeypatch.setattr(cli, "fetch_json", lambda url, params, timeout: {"ok": 1})
    assert cli.main([]) == 0
