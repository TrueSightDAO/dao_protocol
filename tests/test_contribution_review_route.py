"""KAN-321: review routing -- generic route refuses the tag; dedicated route goes native."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from truesight_dao_client.server.main import create_app
from truesight_dao_client.server.native import contribution_review as cr
from truesight_dao_client.server.routes import dao as dao_routes
from truesight_dao_client.server.sheets import telegram_raw_log

client = TestClient(create_app())

SIGNED = (
    "[CONTRIBUTION REVIEW EVENT]\n- Action: Approve\n- Scoring Hash Key: H1\n"
    "- Contributor Name: Ada\n- TDGs Issued: 10\n--------\n"
    "My Digital Signature: KEY\nRequest Transaction ID: SIG"
)


def test_generic_route_refuses_review_events(monkeypatch):
    logged = []
    monkeypatch.setattr(telegram_raw_log, "add_record", lambda *a, **k: logged.append(a))
    r = client.post("/dao/submit_contribution", data={"text": SIGNED})
    assert r.status_code == 403
    assert r.json()["error"] == "review_route_required"
    assert logged == []


def test_generic_route_refuses_tag_anywhere(monkeypatch):
    logged = []
    monkeypatch.setattr(telegram_raw_log, "add_record", lambda *a, **k: logged.append(a))
    r = client.post(
        "/dao/submit_contribution",
        data={"text": "[CONTRIBUTION EVENT]\nnote [CONTRIBUTION REVIEW EVENT]"},
    )
    assert r.status_code == 403 and logged == []


@pytest.fixture
def calls(monkeypatch):
    seen = {"gas": 0, "native": [], "reported": []}
    monkeypatch.setattr(
        dao_routes, "_call_gas_review_webhook", lambda: seen.__setitem__("gas", seen["gas"] + 1)
    )
    monkeypatch.setattr(
        dao_routes.native_runner, "report", lambda exc, flow: seen["reported"].append(flow)
    )

    def process(text, message_id, dry_run=False):
        seen["native"].append((message_id, dry_run))
        if seen.get("boom"):
            raise RuntimeError("sheet down")
        return cr.Plan(cr.PROCESSED, row=4)

    monkeypatch.setattr(dao_routes.contribution_review, "process", process)
    return seen


@pytest.mark.parametrize(
    "mode,native,gas",
    [("", [], 1), ("off", [], 1), ("shadow", [("M1", True)], 1), ("on", [("M1", False)], 0)],
)
def test_process_review_modes(monkeypatch, calls, mode, native, gas):
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_CONTRIBUTION_REVIEW", mode)
    dao_routes._process_review("text", "M1")
    assert calls["native"] == native and calls["gas"] == gas


def test_process_review_failure_falls_back_to_gas(monkeypatch, calls):
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_CONTRIBUTION_REVIEW", "on")
    calls["boom"] = True
    dao_routes._process_review("text", "M1")
    assert calls["gas"] == 1 and calls["reported"] == [cr.FLOW]


def _stub_review_route(monkeypatch, logged, tasks):
    monkeypatch.setattr(
        dao_routes.verify, "verify", lambda text: {"success": True, "public_key": "PK"}
    )
    monkeypatch.setattr(
        dao_routes.sigs,
        "find_by_public_key",
        lambda pk: {"name": "Gary Teh", "email": "g@example.org"},
    )
    monkeypatch.setattr(dao_routes, "_is_governor", lambda name: True)
    monkeypatch.setattr(dao_routes, "_resolve_sentinel_auth", lambda v: "")
    monkeypatch.setattr(dao_routes.validators, "dao_contributor_name", lambda name: name)
    monkeypatch.setattr(dao_routes, "_delete_cache_file", lambda h: True)
    monkeypatch.setattr(
        dao_routes, "_process_review", lambda record, mid: tasks.append((record, mid))
    )

    def add_record(text, **k):
        logged.append(text)
        return "MID9"

    monkeypatch.setattr(telegram_raw_log, "add_record", add_record)


def test_review_route_keeps_contributor_and_passes_message_id(monkeypatch):
    logged, tasks = [], []
    _stub_review_route(monkeypatch, logged, tasks)
    r = client.post("/dao/submit_contribution_review", data={"text": SIGNED})
    assert r.status_code == 200, r.text
    record = logged[0]
    assert "- Contributor Name: Ada\n" in record
    assert cr.parse(record).contributor == "Ada"
    assert tasks == [(record, "MID9")]


def test_review_route_without_contributor(monkeypatch):
    logged, tasks = [], []
    _stub_review_route(monkeypatch, logged, tasks)
    text = SIGNED.replace("- Contributor Name: Ada\n", "")
    r = client.post("/dao/submit_contribution_review", data={"text": text})
    assert r.status_code == 200, r.text
    assert "Contributor Name" not in logged[0]
