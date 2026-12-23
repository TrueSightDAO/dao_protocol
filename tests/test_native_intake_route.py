"""[KAN-280] /dao/submit_contribution claims for an `on` native flow BEFORE intake.

Pins the ordering that keeps the still-enabled Apps Script cron from double
processing: claim -> intake append (with the claimed ids) -> background dispatch
carrying the intake. A failed append releases the claim. With no `on` flow the
route is unchanged (covered by the existing route tests).
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from truesight_dao_client.server import dispatch
from truesight_dao_client.server.crypto import verify
from truesight_dao_client.server.main import create_app
from truesight_dao_client.server.native import intake as native_intake
from truesight_dao_client.server.native import locks as native_locks
from truesight_dao_client.server.routes import dao as dao_route
from truesight_dao_client.server.sheets import base, telegram_raw_log

client = TestClient(create_app())

SIGNED = (
    "[QR CODE UPDATE EVENT]\n- QR Code: 2025_X_1\n--------\n"
    "My Digital Signature: PUBKEY\nRequest Transaction ID: SIG123=="
)


def _arm(monkeypatch, order, claimed=("qr_code_update",)):
    monkeypatch.setattr(verify, "verify", lambda t: {"success": True, "message": "ok"})
    monkeypatch.setattr(native_intake, "flows_to_claim", lambda text: ["qr_code_update"])

    def _claim(meta):
        order.append(("claim", meta.update_id, meta.message_id))
        return claimed

    monkeypatch.setattr(native_intake, "claim", _claim)
    monkeypatch.setattr(
        native_intake, "release", lambda meta, names: order.append(("release", names))
    )


def test_claim_happens_before_the_append_with_the_same_ids(monkeypatch):
    order: list = []
    _arm(monkeypatch, order)

    def _add(text, **k):
        order.append(("append", k.get("update_id"), k.get("message_id")))
        return k["message_id"]

    monkeypatch.setattr(telegram_raw_log, "add_record", _add)
    seen: dict = {}
    monkeypatch.setattr(dispatch, "dispatch_event", lambda text, **k: seen.update(k))
    r = client.post("/dao/submit_contribution", data={"text": SIGNED})
    assert r.status_code == 200
    assert [o[0] for o in order] == ["claim", "append"]
    assert order[0][1:] == order[1][1:]  # the claimed ids ARE the intake row's ids
    assert seen["claimed"] == ("qr_code_update",)
    assert seen["intake"].update_id == order[0][1]


def test_a_failed_append_releases_the_claim(monkeypatch):
    order: list = []
    _arm(monkeypatch, order)

    def boom(text, **k):
        raise telegram_raw_log.AppendFailure("unconfirmed")

    monkeypatch.setattr(telegram_raw_log, "add_record", boom)
    monkeypatch.setattr(dispatch, "dispatch_event", lambda text, **k: None)
    r = client.post("/dao/submit_contribution", data={"text": SIGNED})
    assert r.status_code == 503
    assert order[-1] == ("release", ("qr_code_update",))


def test_new_ids_are_distinct_edgar_ids_and_add_record_uses_them(monkeypatch):
    u, m = telegram_raw_log.new_ids()
    assert u != m and u.startswith("Edgar_") and m.startswith("Edgar_")
    rows: list = []
    monkeypatch.setattr(base, "append_row", lambda sid, rng, row, **k: rows.append(row) or {})
    assert telegram_raw_log.add_record("[X]", update_id=u, message_id=m) == m
    assert rows[0][0] == u and rows[0][3] == m


def test_route_module_wires_the_native_intake():
    assert dao_route.native_intake is native_intake


def _trap_lock(monkeypatch, order):
    """Record the flock so its span can be asserted against claim/append."""
    import contextlib

    @contextlib.contextmanager
    def fake(spreadsheet_id, **k):
        order.append(("lock-enter", spreadsheet_id))
        try:
            yield "/tmp/fake.lock"
        finally:
            order.append(("lock-exit", spreadsheet_id))

    monkeypatch.setattr(native_locks, "spreadsheet_lock", fake)


def test_the_lock_spans_the_claim_and_the_append(monkeypatch):
    order: list = []
    _arm(monkeypatch, order)
    _trap_lock(monkeypatch, order)

    def _add(text, **k):
        order.append(("append", k.get("update_id")))
        return k["message_id"]

    monkeypatch.setattr(telegram_raw_log, "add_record", _add)
    monkeypatch.setattr(dispatch, "dispatch_event", lambda text, **k: None)
    r = client.post("/dao/submit_contribution", data={"text": SIGNED})
    assert r.status_code == 200
    assert [o[0] for o in order] == ["lock-enter", "claim", "append", "lock-exit"]


def test_the_lock_is_taken_even_when_no_flow_claims(monkeypatch):
    """An UNCLAIMED append can still steal the row another flow just predicted."""
    order: list = []
    monkeypatch.setattr(verify, "verify", lambda t: {"success": True, "message": "ok"})
    monkeypatch.setattr(native_intake, "flows_to_claim", lambda text: [])
    _trap_lock(monkeypatch, order)

    def _add(text, **k):
        order.append(("append", k.get("update_id")))
        return "m1"

    monkeypatch.setattr(telegram_raw_log, "add_record", _add)
    monkeypatch.setattr(dispatch, "dispatch_event", lambda text, **k: None)
    r = client.post("/dao/submit_contribution", data={"text": SIGNED})
    assert r.status_code == 200
    assert [o[0] for o in order] == ["lock-enter", "append", "lock-exit"]
    assert order[0][1] == telegram_raw_log.SPREADSHEET_ID  # the chat-log sheet, not a per-flow one


def test_the_claim_carries_the_signature_verified_reporter_only(monkeypatch):
    """KAN-304: IntakeMeta.contributor_name is the VERIFIED signer, else None."""
    from truesight_dao_client.server.native.base import Submitter

    metas: list = []
    for signer in (
        Submitter(name="Gary Teh", email="g@x", is_governor=True),
        None,
        Submitter("", "", False),
    ):
        order: list = []
        _arm(monkeypatch, order)
        monkeypatch.setattr(native_intake, "claim", lambda meta: metas.append(meta) or ())
        monkeypatch.setattr(dao_route, "_resolve_submitter", lambda vr, s=signer: s)
        monkeypatch.setattr(telegram_raw_log, "add_record", lambda text, **k: k["message_id"])
        monkeypatch.setattr(dispatch, "dispatch_event", lambda text, **k: None)
        assert client.post("/dao/submit_contribution", data={"text": SIGNED}).status_code == 200
    assert [m.contributor_name for m in metas] == ["Gary Teh", None, None]


def test_a_claimed_flow_intake_marker_is_written_into_col_r(monkeypatch):
    """KAN-288: the cron's col R dedupe marker is born WITH the intake row."""
    order: list = []
    _arm(monkeypatch, order, claimed=("plot_financing",))
    got: dict = {}
    monkeypatch.setattr(
        telegram_raw_log, "add_record", lambda text, **k: got.update(k) or k["message_id"]
    )
    monkeypatch.setattr(dispatch, "dispatch_event", lambda text, **k: None)
    r = client.post("/dao/submit_contribution", data={"text": SIGNED})
    assert r.status_code == 200
    assert got["api_response"] == "PROCESSED:PLOT_FINANCING_EVENT"


def test_no_marker_kwarg_when_the_claimed_flow_declares_none(monkeypatch):
    order: list = []
    _arm(monkeypatch, order)
    got: dict = {}
    monkeypatch.setattr(
        telegram_raw_log, "add_record", lambda text, **k: got.update(k) or k["message_id"]
    )
    monkeypatch.setattr(dispatch, "dispatch_event", lambda text, **k: None)
    client.post("/dao/submit_contribution", data={"text": SIGNED})
    assert "api_response" not in got


def test_add_record_writes_api_response_into_col_r(monkeypatch):
    rows: list = []
    monkeypatch.setattr(base, "append_row", lambda sid, rng, row, **k: rows.append(row) or {})
    telegram_raw_log.add_record("[X]", update_id="u", message_id="m", api_response="MARK")
    telegram_raw_log.add_record("[X]", update_id="u2", message_id="m2")
    assert rows[0][17] == "MARK" and rows[1][17] is None


def test_intake_marker_resolves_from_the_registry():
    assert native_intake.intake_marker(()) is None
    assert native_intake.intake_marker(("qr_code_update", "nope")) is None
    assert (
        native_intake.intake_marker(("qr_code_update", "plot_financing"))
        == "PROCESSED:PLOT_FINANCING_EVENT"
    )


def test_a_declined_claim_is_skipped_without_a_report(monkeypatch):
    from truesight_dao_client.server.native import base as native_base

    reported: list = []
    spec = native_base.FlowSpec(
        name="declines",
        event_tags=("[X]",),
        spreadsheet_id="s",
        claim=lambda meta: (_ for _ in ()).throw(native_base.NotApplicable("mention only")),
    )
    monkeypatch.setattr(native_intake, "flows_to_claim", lambda text: [spec])
    monkeypatch.setattr(native_intake, "report", lambda exc, name: reported.append(name))
    meta = native_base.IntakeMeta(text="[X]", update_id="u", message_id="m")
    assert native_intake.claim(meta) == ()
    assert reported == []


def test_a_claimed_flow_intake_status_is_written_into_col_j(monkeypatch):
    """KAN-315: the cron's col J status gate is closed WITH the intake row."""
    order: list = []
    _arm(monkeypatch, order, claimed=("currency_definition",))
    got: dict = {}
    monkeypatch.setattr(
        telegram_raw_log, "add_record", lambda text, **k: got.update(k) or k["message_id"]
    )
    monkeypatch.setattr(dispatch, "dispatch_event", lambda text, **k: None)
    r = client.post("/dao/submit_contribution", data={"text": SIGNED})
    assert r.status_code == 200
    assert got["status"] == "EDGAR CLAIMED"


def test_no_status_kwarg_when_the_claimed_flow_declares_none(monkeypatch):
    order: list = []
    _arm(monkeypatch, order)
    got: dict = {}
    monkeypatch.setattr(
        telegram_raw_log, "add_record", lambda text, **k: got.update(k) or k["message_id"]
    )
    monkeypatch.setattr(dispatch, "dispatch_event", lambda text, **k: None)
    client.post("/dao/submit_contribution", data={"text": SIGNED})
    assert "status" not in got


def test_add_record_writes_status_into_col_j(monkeypatch):
    rows: list = []
    monkeypatch.setattr(base, "append_row", lambda sid, rng, row, **k: rows.append(row) or {})
    telegram_raw_log.add_record("[X]", update_id="u", message_id="m", status="EDGAR CLAIMED")
    telegram_raw_log.add_record("[X]", update_id="u2", message_id="m2")
    assert rows[0][9] == "EDGAR CLAIMED" and rows[1][9] == "Pending"
