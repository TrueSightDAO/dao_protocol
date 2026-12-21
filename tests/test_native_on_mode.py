"""[KAN-280] `on` mode with the Apps Script cron still enabled as the backstop.

Governor decision 2026-12-21: native flows handle events for real while the GAS
time-driven triggers stay on for a 7-day observation window. Three guarantees:

1. CLAIM BEFORE INTAKE -- an `on` flow writes the cron's dedupe marker before the
   intake row is appended, so the cron can never also process the submission.
2. NATIVE SUCCESS REPLACES THE WEBHOOK -- a succeeded `on` flow's GAS targets are
   not pinged; everything else in ROUTING behaves as before.
3. NO EVENT IS CLAIMED AND DROPPED -- a failed native run (or failed intake append)
   releases the claim and the GAS webhook still fires.
"""

from __future__ import annotations

import pytest

from truesight_dao_client.server import dispatch
from truesight_dao_client.server.native import base, intake, runner
from truesight_dao_client.server.native.base import IntakeMeta
from tests.native_fakes import Recorder, RecordingHandler, make_spec

QR_TEXT = "[QR CODE UPDATE EVENT]\n- QR Code: 2025_X_1\n- New Status: SOLD\n--------\n"
META = IntakeMeta(text=QR_TEXT, update_id="Edgar_u_001", message_id="Edgar_m_002")


@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path):
    monkeypatch.setattr(base, "REGISTRY", {})
    monkeypatch.delenv("DAO_PROTOCOL_NATIVE_MODES", raising=False)
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_LOCK_DIR", str(tmp_path / "locks"))
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_SHADOW_LOG", str(tmp_path / "shadow.jsonl"))
    yield


def _qr_spec(**kw):
    kw.setdefault("tags", ("[QR CODE UPDATE EVENT]",))
    kw.setdefault("replaces_actions", ("processQrCodeUpdatesFromTelegramChatLogs",))
    return base.register(make_spec("qr_code_update", **kw))


# --- intake.flows_to_claim / claim / release ---------------------------------


def test_only_on_flows_with_a_claim_are_claimed(monkeypatch):
    _qr_spec(claim=Recorder(), release=Recorder())
    base.register(make_spec("no_claim", tags=("[QR CODE UPDATE EVENT]",)))
    assert intake.flows_to_claim(QR_TEXT) == []  # off by default
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_QR_CODE_UPDATE", "shadow")
    assert intake.flows_to_claim(QR_TEXT) == []  # shadow never claims
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_QR_CODE_UPDATE", "on")
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_NO_CLAIM", "on")
    assert [s.name for s in intake.flows_to_claim(QR_TEXT)] == ["qr_code_update"]
    assert intake.flows_to_claim(None) == []


def test_flows_to_claim_contains_a_registry_error(monkeypatch):
    def boom(_t):
        raise RuntimeError("registry")

    monkeypatch.setattr(intake, "flows_for_tags", boom)
    assert intake.flows_to_claim(QR_TEXT) == []


def test_claim_returns_only_successful_claims(monkeypatch):
    good = Recorder()
    _qr_spec(claim=good, release=Recorder())
    base.register(
        make_spec("bad", tags=("[QR CODE UPDATE EVENT]",), claim=Recorder(exc=RuntimeError("x")))
    )
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_MODES", "qr_code_update=on,bad=on")
    assert intake.claim(META) == ("qr_code_update",)
    assert good.calls == [META]


def test_release_calls_each_named_hook_and_survives_every_failure(monkeypatch, caplog):
    rel = Recorder()
    _qr_spec(claim=Recorder(), release=rel)
    base.register(make_spec("no_hook", tags=("[QR CODE UPDATE EVENT]",), claim=Recorder()))
    base.register(
        make_spec(
            "raises",
            tags=("[QR CODE UPDATE EVENT]",),
            claim=Recorder(),
            release=Recorder(exc=RuntimeError("down")),
        )
    )
    intake.release(META, ("qr_code_update", "no_hook", "raises", "unknown"))
    assert rel.calls == [META]
    assert "no release hook" in caplog.text
    assert "release FAILED for raises" in caplog.text


def test_release_of_nothing_is_a_no_op(monkeypatch):
    monkeypatch.setattr(intake, "flows_for_tags", lambda _t: pytest.fail("must not look up"))
    intake.release(META, ())


# --- runner: deferral, intake passthrough, release on failure ----------------


def test_an_unclaimed_on_flow_is_deferred_to_apps_script(monkeypatch):
    handler = RecordingHandler()
    _qr_spec(handler=handler, claim=Recorder(), release=Recorder())
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_QR_CODE_UPDATE", "on")
    [res] = runner.run_for_event(QR_TEXT)
    assert res.status == runner.DEFERRED and res.ok
    assert handler.calls == []


def test_a_claimed_on_flow_runs_with_its_intake(monkeypatch):
    handler = RecordingHandler()
    _qr_spec(handler=handler, claim=Recorder(), release=Recorder())
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_QR_CODE_UPDATE", "on")
    [res] = runner.run_for_event(QR_TEXT, intake=META, claimed=("qr_code_update",))
    assert res.status == runner.SUCCEEDED
    assert handler.calls[0].intake == META and handler.calls[0].dry_run is False


def test_a_failed_claimed_run_releases_the_claim(monkeypatch):
    rel = Recorder()
    _qr_spec(
        handler=RecordingHandler(exc=RuntimeError("sheet down")), claim=Recorder(), release=rel
    )
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_QR_CODE_UPDATE", "on")
    [res] = runner.run_for_event(QR_TEXT, intake=META, claimed=("qr_code_update",))
    assert res.status == runner.FAILED
    assert rel.calls == [META]


def test_a_failed_run_without_a_release_hook_is_logged(monkeypatch, caplog):
    _qr_spec(handler=RecordingHandler(exc=RuntimeError("x")), claim=Recorder())
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_QR_CODE_UPDATE", "on")
    runner.run_for_event(QR_TEXT, intake=META, claimed=("qr_code_update",))
    assert "no release hook" in caplog.text


def test_a_failing_release_is_contained(monkeypatch, caplog):
    _qr_spec(
        handler=RecordingHandler(exc=RuntimeError("x")),
        claim=Recorder(),
        release=Recorder(exc=RuntimeError("y")),
    )
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_QR_CODE_UPDATE", "on")
    [res] = runner.run_for_event(QR_TEXT, intake=META, claimed=("qr_code_update",))
    assert res.status == runner.FAILED
    assert "release FAILED" in caplog.text


def test_a_failure_without_intake_does_not_try_to_release(monkeypatch):
    rel = Recorder()
    _qr_spec(handler=RecordingHandler(exc=RuntimeError("x")), release=rel)  # no claim hook
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_QR_CODE_UPDATE", "on")
    [res] = runner.run_for_event(QR_TEXT)
    assert res.status == runner.FAILED and rel.calls == []


# --- dispatch: a succeeded on flow replaces exactly its GAS targets ----------


@pytest.fixture
def pings(monkeypatch):
    log: list = []
    monkeypatch.setattr(dispatch.webhook_trigger, "trigger", lambda url, action: log.append(action))
    monkeypatch.setattr(dispatch.inventory_snapshot, "publish", lambda: log.append("publish"))
    monkeypatch.setenv("DAO_PROTOCOL_WEBHOOK_QR_CODE_UPDATE", "https://example.test/exec")
    return log


def test_succeeded_on_flow_skips_its_gas_webhook(monkeypatch, pings):
    _qr_spec(handler=RecordingHandler(), claim=Recorder(), release=Recorder())
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_QR_CODE_UPDATE", "on")
    dispatch.dispatch_event(QR_TEXT, intake=META, claimed=("qr_code_update",))
    assert pings == []


def test_failed_on_flow_still_pings_gas(monkeypatch, pings):
    _qr_spec(handler=RecordingHandler(exc=RuntimeError("x")), claim=Recorder(), release=Recorder())
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_QR_CODE_UPDATE", "on")
    dispatch.dispatch_event(QR_TEXT, intake=META, claimed=("qr_code_update",))
    assert pings == ["processQrCodeUpdatesFromTelegramChatLogs"]


def test_shadow_and_deferred_flows_still_ping_gas(monkeypatch, pings):
    _qr_spec(handler=RecordingHandler(), claim=Recorder(), release=Recorder())
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_QR_CODE_UPDATE", "on")
    dispatch.dispatch_event(QR_TEXT)  # no intake -> deferred
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_QR_CODE_UPDATE", "shadow")
    dispatch.dispatch_event(QR_TEXT, intake=META, claimed=())
    assert pings == ["processQrCodeUpdatesFromTelegramChatLogs"] * 2


def test_natively_handled_ignores_unknown_flows_and_odd_results():
    assert dispatch._natively_handled(None) == set()
    ghost = runner.RunResult("not_registered", runner.MODE_ON, runner.SUCCEEDED)
    assert dispatch._natively_handled([ghost, object()]) == set()


def test_a_claimed_duplicate_releases_its_claim(monkeypatch):
    """A resubmission is DUPLICATE (nothing written), but its claim marker WAS written.
    Left behind it duplicates the original's marker, so the runner hands it back."""
    rel = Recorder()
    _qr_spec(handler=RecordingHandler(), seen=lambda text: True, claim=Recorder(), release=rel)
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_QR_CODE_UPDATE", "on")
    [res] = runner.run_for_event(QR_TEXT, intake=META, claimed=("qr_code_update",))
    assert res.status == runner.DUPLICATE
    assert rel.calls == [META]


def test_an_unclaimed_duplicate_releases_nothing(monkeypatch):
    rel = Recorder()
    _qr_spec(handler=RecordingHandler(), seen=lambda text: True, release=rel)
    monkeypatch.setenv("DAO_PROTOCOL_NATIVE_QR_CODE_UPDATE", "shadow")
    [res] = runner.run_for_event(QR_TEXT, intake=META, claimed=())
    assert res.status == runner.DUPLICATE
    assert rel.calls == []
