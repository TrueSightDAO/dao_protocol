"""[KAN-306 / R3] scripts/dao_forms_parity_diff.py -- READ parity evidence.

R3 needs no shadow log: its evidence is a response diff of every daoForms query form
between the live Apps Script and Edgar. The exit code IS the gate (0 match / 1 mismatch /
2 nothing compared), so it is asserted directly.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "dao_forms_parity_diff.py"


@pytest.fixture(scope="module")
def cli():
    spec = importlib.util.spec_from_file_location("dao_forms_parity_diff", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --- build_forms ------------------------------------------------------------------------


def test_build_forms_covers_the_whole_doGet_surface(cli):
    labels = [label for label, _params in cli.build_forms([])]
    assert labels == [
        "no params",
        "recipients=true",
        "list=true",
        "ledgers=true",
        "all_currencies=true",
        "currency_fields=true",
        "list=0",
    ]


def test_build_forms_asks_each_manager_twice(cli):
    forms = cli.build_forms(["Gary%20Teh"])
    assert dict(forms)["manager=Gary Teh"] == {"manager": "Gary%20Teh"}
    assert dict(forms)["manager=Gary Teh&main_only=true"] == {
        "manager": "Gary%20Teh",
        "main_only": "true",
    }


# --- discover_managers ------------------------------------------------------------------


def test_discover_managers_takes_unique_keys_off_the_list_reply(cli):
    reply = {
        "data": {
            "managers": [
                {"key": "Gary%20Teh", "name": "Gary Teh"},
                {"key": "Gary%20Teh", "name": "Gary Teh"},
                {"key": "Kirsten", "name": "Kirsten"},
                {"key": "Third", "name": "Third"},
            ]
        }
    }
    assert cli.discover_managers(lambda _params: reply, limit=2) == ["Gary%20Teh", "Kirsten"]


def test_discover_managers_ignores_a_reply_that_is_not_a_dict(cli):
    assert cli.discover_managers(lambda _params: ["nope"]) == []


def test_discover_managers_ignores_an_entry_without_a_key(cli):
    reply = {"data": {"managers": [{"name": "no key"}, {"key": "K"}]}}
    assert cli.discover_managers(lambda _params: reply) == ["K"]


def test_discover_managers_answers_empty_when_the_fetch_fails(cli):
    def boom(_params):
        raise RuntimeError("GAS unreachable")

    assert cli.discover_managers(boom) == []


# --- normalize / compare / render -------------------------------------------------------


def test_normalize_sorts_keys_and_rounds_numbers(cli):
    assert cli.normalize({"b": 1.000000001, "a": [True, 2]}) == {"a": [True, 2.0], "b": 1.0}


def test_compare_marks_a_matching_pair(cli):
    rows = cli.compare(
        [("list=true", {"list": "true"})], lambda _p: {"ok": 1}, lambda _p: {"ok": 1}
    )
    assert rows[0]["match"] is True
    assert rows[0]["note"] == ""


def test_compare_reports_the_differing_keys(cli):
    rows = cli.compare([("list=true", {})], lambda _p: {"a": 1}, lambda _p: {"a": 2})
    assert rows[0]["match"] is False
    assert "a: GAS=1.0 Edgar=2.0" in rows[0]["note"]


def test_compare_reports_a_non_dict_body(cli):
    rows = cli.compare([("list=true", {})], lambda _p: {"a": 1}, lambda _p: ["nope"])
    assert rows[0]["match"] is False
    assert "!= Edgar" in rows[0]["note"]


def test_compare_names_whichever_side_failed_to_answer(cli):
    def boom(_params):
        raise RuntimeError("refused")

    rows = cli.compare([("list=true", {})], boom, boom)
    assert rows[0]["match"] is False
    assert "GAS fetch failed: refused" in rows[0]["note"]
    assert "Edgar fetch failed: refused" in rows[0]["note"]


def test_render_table_is_a_pipe_table_with_a_row_per_form(cli):
    rows = cli.compare([("list=true", {})], lambda _p: {"a": 1}, lambda _p: {"a": 1})
    table = cli.render_table(rows)
    assert table.splitlines()[0] == "| query form | GAS | Edgar | match | note |"
    assert "`list=true`" in table.splitlines()[2]
    assert "\u2705" in table.splitlines()[2]


# --- main -------------------------------------------------------------------------------


def test_main_list_forms_prints_them_and_exits_zero(cli, capsys):
    assert cli.main(["--managers", "Gary%20Teh", "--list-forms"]) == 0
    out = capsys.readouterr().out
    assert "manager=Gary Teh&main_only=true" in out


def test_main_exits_zero_when_every_form_matches(cli, monkeypatch, capsys):
    monkeypatch.setattr(cli, "fetch_json", lambda *_a, **_k: {"ok": True})
    monkeypatch.setattr(cli, "discover_managers", lambda *_a, **_k: [])
    assert cli.main(["--edgar-url", "http://edgar.test"]) == 0
    assert "\u2705" in capsys.readouterr().out


def test_main_exits_one_on_a_mismatch(cli, monkeypatch):
    def fetch(url, _params, _timeout):
        return {"side": "edgar"} if "edgar" in url else {"side": "gas"}

    monkeypatch.setattr(cli, "fetch_json", fetch)
    monkeypatch.setattr(cli, "discover_managers", lambda *_a, **_k: [])
    assert cli.main(["--edgar-url", "http://edgar.test"]) == 1


def test_main_exits_two_when_nothing_could_be_compared(cli, monkeypatch):
    def fetch(url, _params, _timeout):
        if "edgar" in url:
            raise RuntimeError("refused")
        return {"side": "gas"}

    monkeypatch.setattr(cli, "fetch_json", fetch)
    monkeypatch.setattr(cli, "discover_managers", lambda *_a, **_k: [])
    assert cli.main(["--edgar-url", "http://edgar.test"]) == 2


def test_main_json_emits_the_rows(cli, monkeypatch, capsys):
    monkeypatch.setattr(cli, "fetch_json", lambda *_a, **_k: {"ok": True})
    monkeypatch.setattr(cli, "discover_managers", lambda *_a, **_k: [])
    assert cli.main(["--edgar-url", "http://edgar.test", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["form"] == "no params"


def test_main_gas_only_proves_the_upstream_is_reachable(cli, monkeypatch, capsys):
    monkeypatch.setattr(cli, "fetch_json", lambda *_a, **_k: {"data": {"managers": []}})
    assert cli.main(["--gas-only"]) == 0
    assert "GAS ok" in capsys.readouterr().out


def test_main_gas_only_reports_an_unreachable_upstream(cli, monkeypatch, capsys):
    def boom(*_a, **_k):
        raise RuntimeError("code=000")

    monkeypatch.setattr(cli, "fetch_json", boom)
    assert cli.main(["--gas-only"]) == 2
    assert "GAS unreachable" in capsys.readouterr().err
