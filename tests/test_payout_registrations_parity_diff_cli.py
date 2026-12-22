"""[KAN-306 / R4] scripts/payout_registrations_parity_diff.py -- READ parity evidence."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "payout_registrations_parity_diff.py"

BODY = {"status": "success", "data": {"count": 1, "items": [{"pk_hash": "SECRET-HASH"}]}}


@pytest.fixture(scope="module")
def cli():
    spec = importlib.util.spec_from_file_location("payout_registrations_parity_diff", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_forms_cover_both_actions(cli):
    actions = {params["action"] for _label, params in cli.FORMS}
    assert actions == {"getTreeRecipientMap", "getPendingPayoutRegistrations"}


def test_summary_and_items_tolerate_odd_bodies(cli):
    assert cli._summary(BODY) == "success/1"
    assert cli._summary(["x"]) == "list"
    assert cli._summary({"status": "error"}) == "error/None"
    assert cli._items(["x"]) == [] and cli._items({"data": {"items": "x"}}) == []


def test_difference_names_positions_never_values(cli):
    other = {"status": "success", "data": {"count": 1, "items": [{"pk_hash": "OTHER"}]}}
    note = cli._difference(BODY, other)
    assert note == "1 item(s) differ, first at index [0]" and "SECRET" not in note
    assert cli._difference(BODY, dict(BODY, status="x")) == (
        "envelope differs (status/message/count)"
    )


def test_compare_match_mismatch_and_fetch_failures(cli):
    rows = cli.compare(lambda p: BODY, lambda p: BODY)
    assert all(r["match"] for r in rows) and len(rows) == len(cli.FORMS)
    rows = cli.compare(lambda p: BODY, lambda p: dict(BODY, status="error"))
    assert not rows[0]["match"] and "envelope" in rows[0]["note"]

    def boom(_p):
        raise RuntimeError("SECRET-HASH in a message")

    rows = cli.compare(boom, boom)
    assert rows[0]["note"] == "GAS fetch failed: RuntimeError; Edgar fetch failed: RuntimeError"
    rows = cli.compare(lambda p: BODY, boom)
    assert rows[0]["note"] == "Edgar fetch failed: RuntimeError"


def test_main_exit_codes_and_no_values_printed(cli, monkeypatch, capsys):
    monkeypatch.setattr(cli, "fetch_json", lambda *a: BODY)
    assert cli.main(["--edgar-url", "http://edgar.test/"]) == 0
    out = capsys.readouterr()
    assert "SECRET" not in out.out + out.err and "5/5 forms matched" in out.err

    def fetch(url, params, timeout):
        return BODY if "script.google" in url else {"status": "error"}

    monkeypatch.setattr(cli, "fetch_json", fetch)
    assert cli.main([]) == 1

    def boom(*a):
        raise RuntimeError("x")

    monkeypatch.setattr(cli, "fetch_json", boom)
    assert cli.main([]) == 2
    assert "nothing could be compared" in capsys.readouterr().err
