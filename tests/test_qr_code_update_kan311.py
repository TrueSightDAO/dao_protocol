"""KAN-311: an owner-gated QR cell (guardian, Owner Email) may be overwritten only on the
authority of the SIGNATURE-VERIFIED signer -- never the '- Guardian Override Signer:' text.
"""

from __future__ import annotations

from datetime import datetime, timezone

from truesight_dao_client.server import dispatch
from truesight_dao_client.server.native import base, runner
from truesight_dao_client.server.native import qr_code_update as m
from truesight_dao_client.server.native.base import NativeContext, Submitter
from truesight_dao_client.server.routes import dao

NOW = datetime(2026, 1, 21, 12, 0, tzinfo=timezone.utc)
QR = "2024OSCAR_20260121_12"

HEADERS = ["QR Code"] + [f"h{i}" for i in range(1, 38)]
HEADERS[11] = "Owner Email"  # col L
HEADERS[12] = "Tree Guardian Name"  # col M
HEADERS[13] = "Tree Guardian Email"  # col N

ORDINARY = Submitter(name="Mallory", email="mallory@example.com", is_governor=False)
GOVERNOR = Submitter(name="Gary Teh", email="gary@example.com", is_governor=True)
ADMIN = Submitter(name="TrueSight Admin", email="ADMIN@truesight.me", is_governor=False)
SOPHIA = Submitter(name="Sophia Truesight", email="sophia@truesight.me", is_governor=False)


def _row(owner="alice@example.com", guardian="Bob", guardian_email="bob@example.com"):
    row = [""] * 38
    row[0] = QR
    row[11] = owner
    row[12] = guardian
    row[13] = guardian_email
    return row


def _fake_sheets(monkeypatch, rows):
    calls = {"batch_update": []}
    monkeypatch.setattr(
        m.sheets, "get_values", lambda sid, rng: [list(HEADERS)] + [list(r) for r in rows]
    )
    monkeypatch.setattr(
        m.sheets, "batch_update", lambda sid, data: calls["batch_update"].append((sid, data))
    )
    return calls


def _text(*lines):
    return "[QR CODE UPDATE EVENT]\n" + "\n".join(lines)


GUARDIAN_TAKEOVER = _text(
    f"- QR Code: {QR}",
    "- Tree Guardian Name: Mallory Attacker",
    "- Guardian Override Signer: admin@truesight.me",
)


# --- the reported vulnerability -------------------------------------------------


def test_text_named_admin_is_refused_for_an_ordinary_verified_signer(monkeypatch, caplog):
    _fake_sheets(monkeypatch, [_row()])
    update = m.parse(GUARDIAN_TAKEOVER)
    assert update.override_signer == "admin@truesight.me"
    plan = m.build_plan(update, NOW, verified_signer=ORDINARY)
    assert plan.refused and "Tree Guardian Name" in plan.refused[0]
    assert plan.cells == {}
    assert plan.outcome == "no updates made"
    assert plan.override_text_ignored == "admin@truesight.me"
    assert "ignoring text Guardian Override Signer" in caplog.text


def test_no_verified_signer_fails_closed(monkeypatch):
    _fake_sheets(monkeypatch, [_row()])
    plan = m.build_plan(m.parse(GUARDIAN_TAKEOVER), NOW)
    assert any("Tree Guardian Name" in r for r in plan.refused)
    assert plan.cells == {}


def test_a_plain_string_is_never_authority(monkeypatch):
    """Even the literal admin email as a str (e.g. from text) authorises nothing."""
    _fake_sheets(monkeypatch, [_row()])
    plan = m.build_plan(m.parse(GUARDIAN_TAKEOVER), NOW, verified_signer="admin@truesight.me")
    assert plan.refused and plan.cells == {}


def test_verified_admin_may_override_and_matching_text_is_not_warned(monkeypatch, caplog):
    _fake_sheets(monkeypatch, [_row()])
    plan = m.build_plan(m.parse(GUARDIAN_TAKEOVER), NOW, verified_signer=ADMIN)
    assert plan.refused == []
    assert plan.cells["M2"] == "Mallory Attacker"
    assert plan.outcome == "updated"
    assert "ignoring text Guardian Override Signer" not in caplog.text


def test_verified_governor_may_override_without_any_text_line(monkeypatch):
    _fake_sheets(monkeypatch, [_row()])
    update = m.parse(_text(f"- QR Code: {QR}", "- Tree Guardian Email: new@example.com"))
    plan = m.build_plan(update, NOW, verified_signer=GOVERNOR)
    assert plan.refused == []
    assert plan.cells["N2"] == "new@example.com"


# --- New Email (Owner Email, col L) is gated by the same rule -------------------


def test_new_email_over_an_existing_owner_needs_verified_authority(monkeypatch):
    _fake_sheets(monkeypatch, [_row()])
    text = _text(f"- QR Code: {QR}", "- New Email: attacker@example.com")
    refused = m.build_plan(m.parse(text), NOW, verified_signer=ORDINARY)
    assert any(r.startswith("Owner Email") for r in refused.refused)
    assert refused.cells == {}
    allowed = m.build_plan(m.parse(text), NOW, verified_signer=SOPHIA)
    assert allowed.refused == []
    assert allowed.cells["L2"] == "attacker@example.com"


def test_new_email_on_an_unowned_row_needs_no_override(monkeypatch):
    _fake_sheets(monkeypatch, [_row(owner="", guardian="", guardian_email="")])
    plan = m.build_plan(
        m.parse(_text(f"- QR Code: {QR}", "- New Email: newowner@example.com")),
        NOW,
        verified_signer=ORDINARY,
    )
    assert plan.refused == []
    assert plan.cells["L2"] == "newowner@example.com"


def test_same_owner_email_resubmitted_is_not_an_override(monkeypatch):
    _fake_sheets(monkeypatch, [_row()])
    plan = m.build_plan(
        m.parse(_text(f"- QR Code: {QR}", "- New Email: alice@example.com")),
        NOW,
        verified_signer=ORDINARY,
    )
    assert plan.refused == []


def test_is_authorized_override_signer():
    assert m.is_authorized_override_signer(ADMIN) is True
    assert m.is_authorized_override_signer(SOPHIA) is True
    assert m.is_authorized_override_signer(GOVERNOR) is True
    assert m.is_authorized_override_signer(ORDINARY) is False
    assert m.is_authorized_override_signer("admin@truesight.me") is False
    assert m.is_authorized_override_signer(None) is False


def test_normalize_email():
    assert m.normalize_email(None) == ""
    assert m.normalize_email("  Admin@Truesight.ME ") == "admin@truesight.me"


# --- the verified signer reaches the flow ---------------------------------------


def test_handle_uses_the_context_submitter(monkeypatch):
    _fake_sheets(monkeypatch, [_row()])
    ctx = NativeContext(
        text=GUARDIAN_TAKEOVER, flow=m.FLOW, mode="shadow", dry_run=True, submitter=ORDINARY
    )
    plan = m.handle(ctx)
    assert plan.refused and plan.cells == {}
    ctx_admin = NativeContext(
        text=GUARDIAN_TAKEOVER, flow=m.FLOW, mode="shadow", dry_run=True, submitter=ADMIN
    )
    assert m.handle(ctx_admin).cells["M2"] == "Mallory Attacker"


def test_runner_puts_the_submitter_on_the_context(monkeypatch):
    seen = {}

    def handler(ctx):
        seen["submitter"] = ctx.submitter
        return None

    spec = base.FlowSpec(
        name="kan311_probe", event_tags=("[KAN311 PROBE]",), spreadsheet_id="s", handler=handler
    )
    monkeypatch.setitem(base.REGISTRY, spec.name, spec)
    monkeypatch.setattr(runner, "resolve_mode", lambda name: runner.MODE_SHADOW)
    monkeypatch.setattr(runner, "record_shadow", lambda *a, **k: None, raising=False)
    runner.run_for_event("[KAN311 PROBE] x", submitter=GOVERNOR)
    assert seen["submitter"] is GOVERNOR


def test_dispatch_passes_the_submitter_only_when_known(monkeypatch):
    calls = []
    monkeypatch.setattr(dispatch, "run_for_event", lambda text, **k: calls.append(k) or [])
    monkeypatch.setattr(dispatch, "ROUTING", [])
    dispatch.dispatch_event("[X] a", submitter=GOVERNOR)
    dispatch.dispatch_event("[X] b")
    assert calls == [{"submitter": GOVERNOR}, {}]


# --- the submit route resolves the signer from the VERIFIED key ------------------


def test_resolve_submitter(monkeypatch):
    ok = {"success": True, "public_key": "PK"}
    assert dao._resolve_submitter(None) is None
    assert dao._resolve_submitter({"success": False, "public_key": "PK"}) is None
    assert dao._resolve_submitter({"success": True, "public_key": ""}) is None

    def boom(pk):
        raise RuntimeError("sheets down")

    monkeypatch.setattr(dao.sigs, "find_by_public_key", boom)
    assert dao._resolve_submitter(ok) is None

    monkeypatch.setattr(dao.sigs, "find_by_public_key", lambda pk: None)
    assert dao._resolve_submitter(ok) is None

    monkeypatch.setattr(
        dao.sigs,
        "find_by_public_key",
        lambda pk: {"status": "VERIFYING", "name": "Gary Teh", "email": "g@x.io"},
    )
    assert dao._resolve_submitter(ok) is None, "an unverified key carries no authority"

    monkeypatch.setattr(
        dao.sigs,
        "find_by_public_key",
        lambda pk: {"status": "ACTIVE", "name": " Gary Teh ", "email": " G@X.io "},
    )
    monkeypatch.setattr(dao, "_is_governor", lambda name: name == "Gary Teh")
    assert dao._resolve_submitter(ok) == Submitter("Gary Teh", "g@x.io", True)


def test_dispatch_verified_attaches_the_submitter(monkeypatch):
    calls = []
    monkeypatch.setattr(dao.dispatch, "dispatch_event", lambda text, **k: calls.append(k))
    monkeypatch.setattr(dao, "_resolve_submitter", lambda vr: GOVERNOR if vr else None)
    dao._dispatch_verified("t", {"success": True}, {"intake": "I"})
    dao._dispatch_verified("t", None, {"intake": "I"})
    assert calls == [{"intake": "I", "submitter": GOVERNOR}, {"intake": "I"}]


# --- governor/admin rename re-issues the certificate (Gary, 2026-12-25) ------------


class _CertSpy:
    def __init__(self):
        self.calls = []

    def __call__(self, qr_code, **kw):
        self.calls.append((qr_code, kw))
        return {"status": "reissued" if kw.get("reissue") else "skipped", "qr_code": qr_code}


def _rename(new_name):
    return m.parse(_text(f"- QR Code: {QR}", f"- Tree Guardian Name: {new_name}"))


def test_a_governor_rename_marks_the_plan_and_reissues_the_certificate(monkeypatch):
    _fake_sheets(monkeypatch, [_row(guardian="Hans-Martin Heierling")])
    spy = _CertSpy()
    monkeypatch.setattr(m.tree_certificate, "issue_for_qr", spy)
    update = _rename("House of Heierling")
    plan = m.build_plan(update, NOW, verified_signer=GOVERNOR)
    assert plan.guardian_renamed is True and plan.cells["M2"] == "House of Heierling"
    m._issue_certificate(update, plan)
    assert spy.calls == [(QR, {"reissue": True})]
    assert plan.certificate["status"] == "reissued"


def test_a_first_naming_does_not_reissue(monkeypatch):
    _fake_sheets(monkeypatch, [_row(guardian="")])
    spy = _CertSpy()
    monkeypatch.setattr(m.tree_certificate, "issue_for_qr", spy)
    update = _rename("Bob")
    plan = m.build_plan(update, NOW, verified_signer=ORDINARY)
    assert plan.guardian_renamed is False
    m._issue_certificate(update, plan)
    assert spy.calls == [(QR, {"reissue": False})]


def test_resubmitting_the_same_name_does_not_reissue(monkeypatch):
    _fake_sheets(monkeypatch, [_row(guardian="Bob")])
    spy = _CertSpy()
    monkeypatch.setattr(m.tree_certificate, "issue_for_qr", spy)
    update = _rename("Bob")
    plan = m.build_plan(update, NOW, verified_signer=GOVERNOR)
    assert plan.guardian_renamed is False
    m._issue_certificate(update, plan)
    assert spy.calls == [(QR, {"reissue": False})]


def test_a_refused_rename_issues_nothing(monkeypatch):
    _fake_sheets(monkeypatch, [_row(guardian="Bob")])
    spy = _CertSpy()
    monkeypatch.setattr(m.tree_certificate, "issue_for_qr", spy)
    update = _rename("Mallory")
    plan = m.build_plan(update, NOW, verified_signer=ORDINARY)
    assert plan.guardian_renamed is False and plan.refused
    m._issue_certificate(update, plan)
    assert spy.calls == []


def test_a_guardian_email_override_alone_does_not_reissue(monkeypatch):
    _fake_sheets(monkeypatch, [_row()])
    update = m.parse(_text(f"- QR Code: {QR}", "- Tree Guardian Email: new@example.com"))
    plan = m.build_plan(update, NOW, verified_signer=GOVERNOR)
    assert plan.guardian_renamed is False
